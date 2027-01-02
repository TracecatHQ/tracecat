"""AgentWorker - Temporal worker for agent workflow/control-plane execution."""

from __future__ import annotations

import asyncio
import dataclasses
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from datetime import timedelta

from temporalio import workflow
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)

_MIN_CONCURRENT_WORKFLOW_TASKS = 2
# Workflows terminated on the server can stay cached until the cache is full. At
# about 2-3 MiB each, the SDK default of 1,000 outgrows a 2 GiB pod.
_DEFAULT_MAX_CACHED_WORKFLOWS = 200

with workflow.unsafe.imports_passed_through():
    import uvloop
    from tracecat_ee.agent.activities import AgentActivities
    from tracecat_ee.agent.approvals.service import ApprovalManager
    from tracecat_ee.agent.workflows.durable import DurableAgentWorkflow
    from tracecat_ee.agent.workflows.registry_tool import ExecuteRegistryToolWorkflow
    from tracecat_ee.tunnels.gateways import validate_gateway_config

    from tracecat import config
    from tracecat.agent.mcp.activities import persist_stdio_mcp_connection_activity
    from tracecat.agent.mcp.plugin_tools import log_loaded_internal_tool_plugins
    from tracecat.agent.preset.activities import (
        prepare_agent_run_activity,
        resolve_agent_config_activity,
        resolve_agent_preset_config_activity,
        resolve_agent_preset_version_ref_activity,
        resolve_agents_config_activity,
        resolve_custom_model_provider_config_activity,
    )
    from tracecat.agent.session.activities import get_session_activities
    from tracecat.agent.session.retitle_workflow import (
        RetitleBrokenSessionsWorkflow,
        list_broken_title_sessions_activity,
        retitle_single_session_activity,
    )
    from tracecat.agent.workflow_turns.activities import (
        check_channel_reply_thread_activity,
        open_channel_reply_thread_activity,
        prepare_workflow_agent_turn_activity,
        read_workflow_agent_turn_activity,
        select_workflow_agent_backend_activity,
    )
    from tracecat.agent.workflow_turns.workflows import WorkflowAgentTurnWorkflow
    from tracecat.agent.workflows.mcp_probe import (
        StdioMCPProbeWorkflow,
    )
    from tracecat.cases.agent_invocations.activities import (
        complete_comment_agent_invocation_activity,
        fail_comment_agent_invocation_activity,
        prepare_comment_agent_invocation_activity,
    )
    from tracecat.cases.agent_invocations.workflows import (
        CaseCommentAgentInvocationWorkflow,
    )
    from tracecat.db.engine import verify_rls_enforceable_login
    from tracecat.dsl.client import get_temporal_client
    from tracecat.dsl.interceptor import (
        RuntimeErrorAttributionInterceptor,
    )
    from tracecat.logger import logger
    from tracecat.observability.otel import (
        initialize_platform_tracing,
        shutdown_platform_tracing,
    )
    from tracecat.observability.sentry import (
        initialize_worker_sentry_from_environment,
    )
    from tracecat.storage.blob import close_storage_client_cache
    from tracecat.temporal.worker_lifecycle import run_worker_entrypoint
    from tracecat.triage.agent.activities import (
        complete_triage_pass_activity,
        fail_triage_pass_activity,
        prepare_triage_pass_activity,
    )
    from tracecat.triage.agent.workflows import CaseTriageWorkflow


def new_sandbox_runner() -> SandboxedWorkflowRunner:
    """Create a sandboxed workflow runner with datetime restrictions removed."""
    invalid_module_member_children = dict(
        SandboxRestrictions.invalid_module_members_default.children
    )
    del invalid_module_member_children["datetime"]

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


def get_activities() -> list[Callable[..., object]]:
    """Load all activities needed for agent workflow execution."""
    activities: list[Callable[..., object]] = []

    agent_activities = AgentActivities()
    activities.extend(agent_activities.get_activities())
    activities.extend(ApprovalManager.get_activities())
    activities.append(prepare_agent_run_activity)
    activities.append(resolve_agent_config_activity)
    activities.append(resolve_agent_preset_config_activity)
    activities.append(resolve_agent_preset_version_ref_activity)
    activities.append(resolve_agents_config_activity)
    activities.append(resolve_custom_model_provider_config_activity)
    activities.append(persist_stdio_mcp_connection_activity)
    activities.extend(get_session_activities())
    activities.append(list_broken_title_sessions_activity)
    activities.append(retitle_single_session_activity)
    activities.append(complete_comment_agent_invocation_activity)
    activities.append(fail_comment_agent_invocation_activity)
    activities.append(prepare_comment_agent_invocation_activity)
    activities.append(complete_triage_pass_activity)
    activities.append(fail_triage_pass_activity)
    activities.append(prepare_triage_pass_activity)
    activities.append(prepare_workflow_agent_turn_activity)
    activities.append(read_workflow_agent_turn_activity)
    activities.append(select_workflow_agent_backend_activity)
    activities.append(check_channel_reply_thread_activity)
    activities.append(open_channel_reply_thread_activity)
    return activities


async def main(shutdown_event: asyncio.Event | None = None) -> None:
    """Run the AgentWorker."""
    if shutdown_event is None:
        shutdown_event = asyncio.Event()

    max_concurrent = int(
        os.environ.get("TRACECAT__AGENT_MAX_CONCURRENT_ACTIVITIES") or 100
    )
    threadpool_max_workers = int(
        os.environ.get("TEMPORAL__THREADPOOL_MAX_WORKERS") or 100
    )
    # Unset keeps the SDK default: 100 slots and a 500-thread activation pool.
    workflow_tasks_env = os.environ.get("TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS")
    max_concurrent_workflow_tasks = (
        int(workflow_tasks_env) if workflow_tasks_env else None
    )
    max_cached_workflows = int(
        os.environ.get("TEMPORAL__MAX_CACHED_WORKFLOWS")
        or _DEFAULT_MAX_CACHED_WORKFLOWS
    )
    if max_cached_workflows < 0:
        raise ValueError("TEMPORAL__MAX_CACHED_WORKFLOWS must be at least 0.")
    if (
        max_cached_workflows > 0
        and max_concurrent_workflow_tasks is not None
        and max_concurrent_workflow_tasks < _MIN_CONCURRENT_WORKFLOW_TASKS
    ):
        raise ValueError(
            "TEMPORAL__MAX_CONCURRENT_WORKFLOW_TASKS must be at least 2 when workflow caching is enabled."
        )

    logger.info("Starting AgentWorker")
    log_loaded_internal_tool_plugins()
    validate_gateway_config()
    await verify_rls_enforceable_login()

    initialize_platform_tracing("tracecat-agent-worker")

    # LIFO teardown: storage cache, then tracing. The stack still runs later
    # callbacks when an earlier one raises.
    async with AsyncExitStack() as cleanup:
        cleanup.callback(shutdown_platform_tracing)
        cleanup.push_async_callback(close_storage_client_cache)

        client = await get_temporal_client()

        initialize_worker_sentry_from_environment()
        interceptors = [RuntimeErrorAttributionInterceptor()]

        activities = get_activities()
        logger.debug(
            "Activities loaded",
            activities=[
                getattr(a, "__temporal_activity_definition").name for a in activities
            ],
        )

        with ThreadPoolExecutor(max_workers=threadpool_max_workers) as executor:
            workflows: list[type] = [
                DurableAgentWorkflow,
                CaseCommentAgentInvocationWorkflow,
                CaseTriageWorkflow,
                WorkflowAgentTurnWorkflow,
                ExecuteRegistryToolWorkflow,
                StdioMCPProbeWorkflow,
                RetitleBrokenSessionsWorkflow,
            ]

            async with Worker(
                client,
                task_queue=config.TRACECAT__AGENT_QUEUE,
                activities=activities,
                workflows=workflows,
                workflow_runner=new_sandbox_runner(),
                interceptors=interceptors,
                max_concurrent_activities=max_concurrent,
                max_concurrent_workflow_tasks=max_concurrent_workflow_tasks,
                max_cached_workflows=max_cached_workflows,
                disable_eager_activity_execution=config.TEMPORAL__DISABLE_EAGER_ACTIVITY_EXECUTION,
                activity_executor=executor,
                graceful_shutdown_timeout=timedelta(seconds=30),
            ):
                logger.info(
                    "AgentWorker started, ctrl+c to exit",
                    max_concurrent_workflow_tasks=max_concurrent_workflow_tasks,
                    max_cached_workflows=max_cached_workflows,
                )
                await shutdown_event.wait()
                logger.info("AgentWorker shutdown requested")
            logger.info("Temporal Worker context exited")


if __name__ == "__main__":
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    run_worker_entrypoint(main)
