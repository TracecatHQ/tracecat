"""Cases as agent resources."""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.resources.spec import (
    ResourceKindSpec,
    ResourceOperation,
    SkillReference,
)
from tracecat.agent.resources.types import ResourceAccess, ResourceKind
from tracecat.agent.skill.types import SkillResources
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.db.models import AgentPresetVersionResource, Case
from tracecat.identifiers import WorkspaceID

_SLUG_RE = re.compile(r"case_(\d+)")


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


@dataclass(frozen=True, slots=True)
class CaseResource:
    id: uuid.UUID
    case_number: int


class CaseResourceKind(ResourceKindSpec[CaseResource]):
    kind = ResourceKind.CASE
    pinned_arg = "case_id"
    binding_column = AgentPresetVersionResource.__table__.c.case_id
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
    ) -> dict[uuid.UUID, CaseResource]:
        # Never load the summary: it is user text and must stay out of prompts.
        stmt = select(Case.id, Case.case_number).where(
            Case.workspace_id == workspace_id, Case.id.in_(resource_ids)
        )
        return {
            case_id: CaseResource(id=case_id, case_number=number)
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

    def name(self, resource: CaseResource) -> str:
        return f"CASE-{resource.case_number:04d}"

    async def names_for_slugs(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        slugs: Collection[str],
    ) -> dict[uuid.UUID, str]:
        numbers = {
            int(match[1]) for slug in slugs if (match := _SLUG_RE.fullmatch(slug))
        }
        if not numbers:
            return {}
        stmt = select(Case.id, Case.case_number).where(
            Case.workspace_id == workspace_id, Case.case_number.in_(numbers)
        )
        return {
            case_id: self.name(CaseResource(id=case_id, case_number=number))
            for case_id, number in (await session.execute(stmt)).tuples()
        }
