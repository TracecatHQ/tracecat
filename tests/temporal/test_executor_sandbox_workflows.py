"""Temporal execution and replay tests for executor worker sandboxed workflows."""

from __future__ import annotations

import uuid

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from tracecat_ee.secrets.references.workflows import SecretReferenceCheckWorkflow

from tracecat.auth.types import Role
from tracecat.dsl._converter import get_data_converter
from tracecat.executor.worker import new_sandbox_runner
from tracecat.registry.sync.schemas import (
    RegistryArtifactsBackfillItem,
    RegistryArtifactsBackfillItemResult,
    RegistryArtifactsBackfillRequest,
    RegistrySyncRequest,
    RegistrySyncResult,
)
from tracecat.registry.sync.workflow import (
    RegistryArtifactsBackfillWorkflow,
    RegistrySyncWorkflow,
)
from tracecat.secrets.schemas import (
    SecretReferenceCheckRequest,
    SecretReferenceCheckResult,
)

pytestmark = [pytest.mark.anyio, pytest.mark.temporal]

TEST_SERVER_VERSION = "v1.40.0"


async def test_registry_sync_workflow_executes_and_replays_in_executor_sandbox() -> (
    None
):
    """RegistrySyncWorkflow executes and replays cleanly with Tracecat modules passed through."""
    expected_uri = "s3://registry-artifacts/test/site-packages.tar.gz"
    expected_sha = "a" * 40
    seen_repo_ids: list[uuid.UUID] = []

    @activity.defn(name="sync_registry_activity")
    async def stub_sync_registry(
        request: RegistrySyncRequest,
    ) -> RegistrySyncResult:
        seen_repo_ids.append(request.repository_id)
        return RegistrySyncResult(
            commit_sha=expected_sha,
            actions=[],
            artifact_uri=expected_uri,
        )

    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=get_data_converter(),
        test_server_download_version=TEST_SERVER_VERSION,
    ) as env:
        queue = f"executor-sandbox-test-{uuid.uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[RegistrySyncWorkflow],
            activities=[stub_sync_registry],
            workflow_runner=new_sandbox_runner(),
        ):
            repo_id = uuid.uuid4()
            handle = await env.client.start_workflow(
                RegistrySyncWorkflow.run,
                RegistrySyncRequest(
                    repository_id=repo_id,
                    origin="tracecat_registry",
                    origin_type="builtin",
                ),
                id=f"registry-sync-{uuid.uuid4()}",
                task_queue=queue,
            )
            result = await handle.result()

        assert seen_repo_ids == [repo_id]
        assert result.commit_sha == expected_sha
        assert result.artifact_uri == expected_uri

        history = await handle.fetch_history()
        replayer = Replayer(
            workflows=[RegistrySyncWorkflow],
            workflow_runner=new_sandbox_runner(),
            data_converter=get_data_converter(),
        )
        await replayer.replay_workflow(history)


async def test_executor_secondary_workflows_execute_and_replay_in_executor_sandbox() -> (
    None
):
    """RegistryArtifactsBackfillWorkflow and SecretReferenceCheckWorkflow run cleanly."""
    version_id = uuid.uuid4()
    secret_id = uuid.uuid4()

    @activity.defn(name="backfill_registry_artifacts_activity")
    async def stub_backfill(
        item: RegistryArtifactsBackfillItem,
    ) -> RegistryArtifactsBackfillItemResult:
        return RegistryArtifactsBackfillItemResult(
            version_id=item.version_id,
            status="created",
        )

    @activity.defn(name="check_secret_reference_activity")
    async def stub_secret_check(
        request: SecretReferenceCheckRequest,
    ) -> SecretReferenceCheckResult:
        del request
        return SecretReferenceCheckResult(ok=True, message="ok")

    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=get_data_converter(),
        test_server_download_version=TEST_SERVER_VERSION,
    ) as env:
        queue = f"executor-sandbox-secondary-{uuid.uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[
                RegistryArtifactsBackfillWorkflow,
                SecretReferenceCheckWorkflow,
            ],
            activities=[stub_backfill, stub_secret_check],
            workflow_runner=new_sandbox_runner(),
        ):
            backfill_handle = await env.client.start_workflow(
                RegistryArtifactsBackfillWorkflow.run,
                RegistryArtifactsBackfillRequest(
                    items=[
                        RegistryArtifactsBackfillItem(
                            version_id=version_id,
                            version="1.0.0",
                            tarball_uri="s3://registry-artifacts/test/v1/site-packages.tar.gz",
                        )
                    ]
                ),
                id=f"registry-backfill-{uuid.uuid4()}",
                task_queue=queue,
            )
            backfill_result = await backfill_handle.result()

            secret_handle = await env.client.start_workflow(
                SecretReferenceCheckWorkflow.run,
                SecretReferenceCheckRequest(
                    secret_id=secret_id,
                    role=Role(
                        type="user",
                        service_id="tracecat-api",
                        user_id=uuid.uuid4(),
                        organization_id=uuid.uuid4(),
                        workspace_id=uuid.uuid4(),
                    ),
                ),
                id=f"secret-check-{uuid.uuid4()}",
                task_queue=queue,
            )
            secret_result = await secret_handle.result()

        assert backfill_result.requested_count == 1
        assert backfill_result.results[0].version_id == version_id
        assert backfill_result.results[0].status == "created"
        assert secret_result.ok is True

        replayer = Replayer(
            workflows=[
                RegistryArtifactsBackfillWorkflow,
                SecretReferenceCheckWorkflow,
            ],
            workflow_runner=new_sandbox_runner(),
            data_converter=get_data_converter(),
        )
        await replayer.replay_workflow(await backfill_handle.fetch_history())
        await replayer.replay_workflow(await secret_handle.fetch_history())
