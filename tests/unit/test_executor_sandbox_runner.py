"""Tests for the executor worker's Temporal sandbox runner configuration."""

from __future__ import annotations

import importlib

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
    # Because `tracecat` and `tracecat_ee` are passed through, the executor's workflow
    # modules run as host modules rather than sandboxed copies; Temporal's sandbox no
    # longer enforces determinism guards on them, so workflow bodies must stay
    # deterministic by review.
    restricted_modules = restrictions.invalid_module_members.children
    assert "datetime" not in restricted_modules


def test_executor_sandbox_importer_reuses_host_workflow_classes() -> None:
    """Importing executor workflow modules through the sandbox importer returns host classes."""
    runner = new_sandbox_runner()
    importer = Importer(runner.restrictions, RestrictionContext())

    with importer.applied():
        sync_mod = importlib.import_module("tracecat.registry.sync.workflow")
        secret_mod = importlib.import_module("tracecat_ee.secrets.references.workflows")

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
