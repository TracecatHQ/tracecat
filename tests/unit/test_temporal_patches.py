from tracecat.temporal.patches import (
    ExecuteRegistryToolWorkflowPatch,
    WorkflowPatch,
    WorkspaceSyncLifecycleWorkflowPatch,
)


def test_workflow_patch_ids_are_history_stable() -> None:
    assert {patch.name: patch.value for patch in WorkflowPatch} == {
        "ACTION_HEARTBEAT_TIMEOUT_RETRY": "dsl-action-heartbeat-timeout-retry-v1",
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
