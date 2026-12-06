"""Runtime availability gate for built-in content-pack workflows.

Checked once at the start of a built-in workflow run, after the run environment
resolves and before any workflow action executes. Custom workflows do not carry
a ``content_pack_alias`` and pay zero extra activities or round trips.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity

from tracecat.auth.types import Role
from tracecat.content_pack.evaluate import builtin_workflow, connected_ids
from tracecat.content_pack.facts import ContentPackFactsService
from tracecat.content_pack.manifest import load_manifest
from tracecat.content_pack.types import content_pack_identity_from_source_id
from tracecat.db.engine import get_async_session_tenant_context_manager
from tracecat.db.models import ManagedResource
from tracecat.identifiers.workflow import AnyWorkflowID, WorkflowUUID
from tracecat.managed_resources.enums import ManagedResourcePackage
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
)
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.temporal.errors import (
    activity_error_boundary,
    raise_application_error_from_classification,
)
from tracecat.workspace_sync.enums import SyncResourceType


class CheckContentPackWorkflowAvailabilityInput(BaseModel):
    """Inputs for ``check_content_pack_workflow_availability_activity``."""

    role: Role
    workflow_id: WorkflowUUID
    workflow_alias: str
    environment: str = DEFAULT_SECRETS_ENVIRONMENT

    @field_validator("workflow_id", mode="before")
    @classmethod
    def validate_workflow_id(cls, value: AnyWorkflowID) -> WorkflowUUID:
        return WorkflowUUID.new(value)


async def lookup_content_pack_workflow_alias(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    workflow_id: uuid.UUID,
) -> str | None:
    """Return the built-in pack alias if ``workflow_id`` is a content-pack workflow."""
    source_id = await session.scalar(
        select(ManagedResource.source_id).where(
            ManagedResource.workspace_id == workspace_id,
            ManagedResource.package == ManagedResourcePackage.CONTENT_PACK.value,
            ManagedResource.resource_type == SyncResourceType.WORKFLOW.value,
            ManagedResource.local_id == workflow_id,
        )
    )
    if not isinstance(source_id, str):
        return None
    return content_pack_identity_from_source_id(source_id)


async def list_content_pack_workflow_aliases(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> dict[uuid.UUID, str]:
    """Return ``{workflow_id: alias}`` for every content-pack workflow in a workspace."""
    rows = (
        (
            await session.execute(
                select(ManagedResource.local_id, ManagedResource.source_id).where(
                    ManagedResource.workspace_id == workspace_id,
                    ManagedResource.package
                    == ManagedResourcePackage.CONTENT_PACK.value,
                    ManagedResource.resource_type == SyncResourceType.WORKFLOW.value,
                )
            )
        )
        .tuples()
        .all()
    )
    aliases: dict[uuid.UUID, str] = {}
    for local_id, source_id in rows:
        alias = content_pack_identity_from_source_id(source_id)
        if alias is not None:
            aliases[local_id] = alias
    return aliases


async def check_content_pack_workflow_availability(
    session: AsyncSession,
    *,
    role: Role,
    workflow_id: uuid.UUID,
    workflow_alias: str,
    environment: str,
) -> None:
    """Verify all required connections for a built-in workflow in ``environment``.

    Raises a non-retryable user ``ApplicationError`` when any required
    connection is not configured in ``environment``. Detached or retired
    workflows (no longer owned as a ``content_pack`` managed resource) pass
    through without blocking.
    """
    workspace_id = role.workspace_id
    if workspace_id is None:
        return
    live_alias = await lookup_content_pack_workflow_alias(
        session, workspace_id, workflow_id
    )
    if live_alias is None:
        # Workflow was detached or retired after dispatch; treat as ordinary custom workflow.
        return

    manifest = load_manifest()
    wf = builtin_workflow(manifest, live_alias) or builtin_workflow(
        manifest, workflow_alias
    )
    if wf is None or not wf.requires:
        return

    facts = await ContentPackFactsService(session, role=role).connection_facts(
        environment=environment
    )
    connected = connected_ids(manifest, facts)
    missing = [conn_id for conn_id in wf.requires if conn_id not in connected]
    if not missing:
        return

    connection_names = {conn.id: conn.name for conn in manifest.connections}
    missing_names = [connection_names.get(conn_id, conn_id) for conn_id in missing]
    missing_label = ", ".join(missing_names)
    classification = RuntimeErrorClassification.user(
        kind=RuntimeErrorKind.WORKFLOW_CONTENT_PACK_UNAVAILABLE,
        message=(
            f"Built-in workflow '{wf.title}' ({wf.alias}) is unavailable in "
            f"environment '{environment}': connect {missing_label}."
        ),
        retry_disposition=RetryDisposition.NON_RETRYABLE,
    )
    raise_application_error_from_classification(
        classification,
        {
            "code": "content_pack_workflow_unavailable",
            "workflow_alias": wf.alias,
            "environment": environment,
            "missing_connections": missing,
            "missing_connection_names": missing_names,
        },
    )


def _availability_lookup_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.WORKFLOW_BOOTSTRAP_UNAVAILABLE,
        message="Tracecat could not verify built-in workflow connection availability",
        retry_disposition=RetryDisposition.RETRYABLE,
        cause=error,
    )


@activity.defn
async def check_content_pack_workflow_availability_activity(
    input: CheckContentPackWorkflowAvailabilityInput,
) -> None:
    """Start-of-run activity checking required connections for a built-in workflow."""
    workspace_id = input.role.workspace_id
    if workspace_id is None:
        return
    with activity_error_boundary(_availability_lookup_error_classification):
        async with get_async_session_tenant_context_manager(
            workspace_id=workspace_id
        ) as session:
            await check_content_pack_workflow_availability(
                session,
                role=input.role,
                workflow_id=input.workflow_id,
                workflow_alias=input.workflow_alias,
                environment=input.environment,
            )
