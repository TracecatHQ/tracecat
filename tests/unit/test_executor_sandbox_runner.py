"""Tests for the executor worker's Temporal sandbox runner configuration."""

from __future__ import annotations

import pytest
from temporalio import workflow
from tracecat_ee.secrets.references.workflows import SecretReferenceCheckWorkflow

from tracecat.executor.worker import new_sandbox_runner
from tracecat.registry.sync.workflow import (
    RegistryArtifactsBackfillWorkflow,
    RegistrySyncWorkflow,
)


def test_executor_sandbox_runner_passes_through_tracecat_modules() -> None:
    """Executor sandbox passes through Tracecat packages while keeping determinism guards."""
    runner = new_sandbox_runner()
    restrictions = runner.restrictions

    assert {
        "tracecat",
        "tracecat_ee",
        "tracecat_registry",
        "beartype",
    } <= restrictions.passthrough_modules

    # Datetime restriction stays relaxed for Pydantic compatibility (matching DSL worker),
    # while core non-determinism guards remain enforced.
    restricted_modules = restrictions.invalid_module_members.children
    assert "datetime" not in restricted_modules
    assert {"os", "random", "time"} <= restricted_modules.keys()


@pytest.mark.anyio
async def test_executor_sandbox_runner_prepares_registered_workflows() -> None:
    """All workflows registered on ExecutorWorker prepare cleanly under the sandbox."""
    runner = new_sandbox_runner()
    for workflow_cls in (
        RegistrySyncWorkflow,
        RegistryArtifactsBackfillWorkflow,
        SecretReferenceCheckWorkflow,
    ):
        definition = workflow._Definition.must_from_class(workflow_cls)
        runner.prepare_workflow(definition)
