"""Tests for the executor worker's Temporal sandbox runner configuration."""

from __future__ import annotations

import pytest
from temporalio import workflow
from temporalio.worker.workflow_sandbox._importer import Importer
from temporalio.worker.workflow_sandbox._restrictions import RestrictionContext
from tracecat_ee.secrets.references.workflows import SecretReferenceCheckWorkflow

from tracecat.executor.worker import new_sandbox_runner
from tracecat.registry.sync.workflow import (
    RegistryArtifactsBackfillWorkflow,
    RegistrySyncWorkflow,
)


def test_executor_sandbox_runner_passes_through_tracecat_modules() -> None:
    """Executor sandbox passes through Tracecat packages, matching DSL and agent workers."""
    runner = new_sandbox_runner()
    restrictions = runner.restrictions

    assert {
        "tracecat",
        "tracecat_ee",
        "tracecat_registry",
        "beartype",
    } <= restrictions.passthrough_modules

    # Datetime stays relaxed for Pydantic compatibility (matching DSL/agent workers).
    # Core stdlib restriction config stays enabled on the runner, though because
    # `tracecat` and `tracecat_ee` are passed through, the executor's workflow modules
    # run as host modules and are no longer guarded by the sandbox; workflow bodies
    # must stay deterministic by review.
    restricted_modules = restrictions.invalid_module_members.children
    assert "datetime" not in restricted_modules
    assert {"os", "random", "time"} <= restricted_modules.keys()


def test_executor_sandbox_importer_reuses_host_workflow_classes() -> None:
    """Importing executor workflow modules through the sandbox importer returns host classes."""
    runner = new_sandbox_runner()
    importer = Importer(runner.restrictions, RestrictionContext())

    # Use real `import` statements inside `importer.applied()` so Temporal's
    # `__import__` sandbox hook is exercised rather than bypassed via importlib.
    with importer.applied():
        from tracecat_ee.secrets.references import workflows as secret_mod

        from tracecat.registry.sync import workflow as sync_mod

    assert sync_mod.RegistrySyncWorkflow is RegistrySyncWorkflow
    assert (
        sync_mod.RegistryArtifactsBackfillWorkflow is RegistryArtifactsBackfillWorkflow
    )
    assert secret_mod.SecretReferenceCheckWorkflow is SecretReferenceCheckWorkflow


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
