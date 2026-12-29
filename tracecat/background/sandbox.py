"""Sandbox configuration for platform background workflows."""

from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)


def new_sandbox_runner() -> SandboxedWorkflowRunner:
    """Preserve workflow restrictions without reimporting app or beartype modules."""
    # FastMCP dependencies install a global beartype import hook. Reloading the
    # hook inside the sandbox recursively imports its partially initialized state.
    # Tracecat modules pass through as on the DSL worker: without passthrough,
    # transitively imported Tracecat type modules are absent from the sandbox's
    # sys.modules (breaking typing.get_type_hints() during payload decoding) and
    # reimported classes lose identity with the outer modules.
    return SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules(
            "beartype", "tracecat", "tracecat_ee"
        )
    )
