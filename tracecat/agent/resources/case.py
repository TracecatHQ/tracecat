"""Cases as agent resources."""

from __future__ import annotations

import uuid
from collections.abc import Collection

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.resources.enums import ResourceAccess, ResourceKind
from tracecat.agent.resources.spec import ResourceKindSpec
from tracecat.agent.resources.types import (
    LoadedResource,
    ResourceOperation,
    SkillReference,
)
from tracecat.agent.skill.types import SkillResources
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.db.models import AgentPresetVersionResource, Case
from tracecat.identifiers import WorkspaceID


class _NoArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _UpdateCaseArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str | None = Field(default=None, description="New case summary.")
    description: str | None = Field(default=None, description="New description.")
    append: bool = Field(
        default=False,
        description="Append `description` to the existing description.",
    )
    status: CaseStatus | None = Field(default=None)
    priority: CasePriority | None = Field(default=None)
    severity: CaseSeverity | None = Field(default=None)


class _CreateCommentArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, description="Comment text.")


def _loaded_case(case_id: uuid.UUID, case_number: int) -> LoadedResource:
    name = f"CASE-{case_number:04d}"
    return LoadedResource(
        name=name, description=f"Case {name}.", pinned_value=str(case_id)
    )


class CaseResourceKind(ResourceKindSpec):
    kind = ResourceKind.CASE
    pinned_arg = "case_id"
    binding_column = AgentPresetVersionResource.__table__.c.case_id
    read_scope = "case:read"
    update_scope = "case:update"
    operations = (
        ResourceOperation(
            name="get",
            access=ResourceAccess.READ,
            action="core.cases.get_case",
            summary="Get the case",
            arguments=_NoArguments,
        ),
        ResourceOperation(
            name="list_comments",
            access=ResourceAccess.READ,
            action="core.cases.list_comments",
            summary="List the case's comments",
            arguments=_NoArguments,
        ),
        ResourceOperation(
            name="update",
            access=ResourceAccess.WRITE,
            action="core.cases.update_case",
            summary="Update the case",
            arguments=_UpdateCaseArguments,
        ),
        ResourceOperation(
            name="add_comment",
            access=ResourceAccess.WRITE,
            action="core.cases.create_comment",
            summary="Comment on the case",
            arguments=_CreateCommentArguments,
        ),
    )

    async def load(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        resource_ids: Collection[uuid.UUID],
    ) -> dict[uuid.UUID, LoadedResource]:
        # Never load the summary: it is user text and must stay out of prompts.
        stmt = select(Case.id, Case.case_number).where(
            Case.workspace_id == workspace_id, Case.id.in_(resource_ids)
        )
        return {
            case_id: _loaded_case(case_id, number)
            for case_id, number in (await session.execute(stmt)).tuples()
        }

    def skill_references(self, resources: SkillResources) -> list[SkillReference]:
        return [
            SkillReference(key=str(ref.id), access=ref.access)
            for ref in resources.cases
        ]

    async def resolve_skill_references(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        keys: Collection[str],
    ) -> dict[str, uuid.UUID]:
        found = await self.load(session, workspace_id, {uuid.UUID(key) for key in keys})
        return {str(case_id): case_id for case_id in found}
