"""Sandbox configuration for platform background workflows."""

from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)


def new_sandbox_runner() -> SandboxedWorkflowRunner:
    """Preserve workflow restrictions without reimporting app or beartype modules."""
    # FastMCP dependencies install a global beartype import hook. Reloading the
    # hook inside the sandbox recursively imports its partially initialized state.
    # Tracecat modules pass through as on the DSL worker: a class reimported in
    # the sandbox is not the class the data converter decodes activity results
    # into, so a workflow fails to decode its own types.
    return SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules(
            "beartype", "tracecat", "tracecat_ee"
        )
    )
