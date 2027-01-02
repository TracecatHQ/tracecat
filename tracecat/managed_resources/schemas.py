"""API contracts for a workspace's managed resources."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from tracecat.workspace_sync.enums import SyncResourceType


class ManagedResourceRead(BaseModel):
    """One managed resource, for the "Managed by Tracecat" badge."""

    resource_type: SyncResourceType
    local_id: uuid.UUID
    source_id: str
    deployed_tag: str = Field(
        description="Content pack version the resource came from."
    )
    deployed_commit_sha: str
    deployed_at: datetime = Field(description="When the content pack last wrote it.")
    case_field_name: str | None = Field(
        default=None,
        description=(
            "For a case field, its current schema key. Case fields have no row "
            "id, and the key can differ from ``source_id``."
        ),
    )
    workflow_id: str | None = Field(
        default=None,
        description="For a workflow, its short ``wf_`` id, as workflow APIs return it.",
    )
    package_skill_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description=(
            "For an agent preset, the skills the content pack binds to it. They "
            "cannot be removed; skills the customer added can."
        ),
    )


class DetachedCopyRead(BaseModel):
    """A customer-owned copy made by detaching a managed resource."""

    resource_type: SyncResourceType
    local_id: uuid.UUID
    original_local_id: uuid.UUID
    original_name: str
    detached_at: datetime
    case_field_name: str | None = Field(
        default=None, description="For a case field copy, its current schema key."
    )
    workflow_id: str | None = Field(
        default=None,
        description="For a workflow copy, its short ``wf_`` id.",
    )


class ManagedResourceDetach(BaseModel):
    """Detach a managed resource into an editable copy named ``new_name``."""

    resource_type: SyncResourceType
    local_id: uuid.UUID
    new_name: str = Field(min_length=1, max_length=100)
