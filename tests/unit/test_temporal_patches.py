from tracecat.temporal.patches import (
    DurableAgentWorkflowPatch,
    ExecuteRegistryToolWorkflowPatch,
    WorkflowPatch,
    WorkspaceSyncLifecycleWorkflowPatch,
)


def test_workflow_patch_ids_are_history_stable() -> None:
    assert {patch.name: patch.value for patch in WorkflowPatch} == {
        "ACTION_HEARTBEAT_TIMEOUT_RETRY": "dsl-action-heartbeat-timeout-retry-v1",
        "ACTION_HEARTBEAT_TIMEOUT_CLASSIFICATION": (
            "dsl-action-heartbeat-timeout-classification-v1"
        ),
        "ACTION_WORKER_SHUTDOWN_RETRY": "dsl-action-worker-shutdown-retry-v1",
        "COMPILE_DSL_DEPENDENCIES": "dsl-compile-dependencies-v1",
        "ERROR_OWNER_SEARCH_ATTRIBUTE": "dsl-error-owner-search-attribute-v1",
        "ERROR_OWNER_CONTROL_FLOW": "dsl-error-owner-control-flow-v1",
        "ERROR_OWNER_AFTER_HANDLER": "dsl-error-owner-after-handler-v1",
        "PRESERVE_ORIGINAL_ERROR_AFTER_HANDLER_FAILURE": (
            "dsl-preserve-original-error-after-handler-failure-v1"
        ),
        "PRESERVE_RETURN_CANCELLATION": "dsl-preserve-return-cancellation-v1",
        "PRESERVE_RUN_IF_CANCELLATION": "dsl-preserve-run-if-cancellation-v1",
        "PRESERVE_TEMPORAL_CANCELLATION": "dsl-preserve-temporal-cancellation-v1",
        "RUNTIME_ERROR_ATTRIBUTION_INTERCEPTOR": (
            "runtime-error-attribution-interceptor-v1"
        ),
        "AGENT_ACTIONS_ON_SESSION_BACKEND": "dsl-agent-actions-on-session-backend-v1",
        "ADMISSION_RUN_LIMITS": "dsl-admission-run-limits-v1",
        "ADMISSION_WAKE_ON_RELEASE": "dsl-admission-wake-on-release-v1",
        "ADMISSION_QUEUED_FALLBACK": "dsl-admission-queued-fallback-v1",
        "PRESET_AGENT_CHANNEL_REPLY": "dsl-preset-agent-channel-reply-v1",
        "RUN_LIMITS_REGULAR_ACTIVITY": "dsl-run-limits-regular-activity-v1",
    }


def test_registry_tool_workflow_patch_ids_are_history_stable() -> None:
    assert {patch.name: patch.value for patch in ExecuteRegistryToolWorkflowPatch} == {
        "ACTIVITY_TIMEOUT": "registry-tool-activity-timeout-v1",
        "PRESERVE_TEMPORAL_CANCELLATION": (
            "registry-tool-preserve-temporal-cancellation-v1"
        ),
    }


def test_workspace_sync_lifecycle_workflow_patch_ids_are_history_stable() -> None:
    assert {
        patch.name: patch.value for patch in WorkspaceSyncLifecycleWorkflowPatch
    } == {
        "WAIT_FOR_ACTIVATION_TRANSITION": (
            "workspace-sync-wait-for-activation-transition-v1"
        ),
    }


def test_durable_agent_workflow_patch_ids_are_history_stable() -> None:
    assert {patch.name: patch.value for patch in DurableAgentWorkflowPatch} == {
        "BUILD_AGENT_TOOL_DEFINITIONS": (
            "tracecat_ee.agent.workflows.durable.build_agent_tool_definitions"
        ),
        "EMIT_PRE_STREAM_SESSION_ERRORS": (
            "tracecat_ee.agent.workflows.durable.emit_pre_stream_session_errors"
        ),
        "PERSIST_SESSION_ERROR": (
            "tracecat_ee.agent.workflows.durable.persist_session_error"
        ),
        "AGENT_REQUEST_CANCEL": "durable-agent-request-cancel-v1",
        "UPSERT_TRACECAT_SEARCH_ATTRIBUTES": (
            "durable-agent-upsert-tracecat-search-attributes-v1"
        ),
        "LOAD_TERMINAL_MESSAGE_HISTORY": (
            "durable-agent-load-terminal-message-history-v1"
        ),
        "PRESERVE_RESUMED_AGENT_BINDINGS": (
            "durable-agent-preserve-resumed-agent-bindings-v1"
        ),
        "RESOLVE_AGENTS_PER_TURN": "durable-agent-resolve-agents-per-turn-v1",
        "FINALIZE_TURN": "durable-agent-finalize-turn-v1",
        "FINALIZE_TURN_WITH_END": "durable-agent-finalize-turn-with-end-v1",
        "REMINT_SCOPE_TOKENS": "durable-agent-remint-scope-tokens-v1",
        "APPROVAL_STREAM_V2": "durable-agent-approval-stream-v2",
        "RESOLVE_AGENT_CONFIG": "durable-agent-resolve-agent-config-v1",
        "APPROVED_INTERNAL_TOOLS_VIA_MCP": (
            "durable-agent-approved-internal-tools-via-mcp-v1"
        ),
        "DENY_APPROVED_ACTIONS_OUTSIDE_POLICY": (
            "durable-agent-deny-unlisted-approved-actions-v1"
        ),
        "BATCH_PREP_ACTIVITIES": "durable-agent-batch-prep-activities-v1",
        "PREP_PLATFORM_RETRY_CANCEL": "durable-agent-prep-platform-retry-cancel-v1",
    }


def test_all_temporal_patch_ids_are_globally_unique() -> None:
    all_values = [
        patch.value
        for enum_cls in (
            WorkflowPatch,
            ExecuteRegistryToolWorkflowPatch,
            WorkspaceSyncLifecycleWorkflowPatch,
            DurableAgentWorkflowPatch,
        )
        for patch in enum_cls
    ]
    assert len(all_values) == len(set(all_values))
