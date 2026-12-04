"""Case type reads that depend only on the database models.

The cases, case fields and tables services use these, and the case types
service imports those services, so the shared reads live below both.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.case_types.schemas import CaseTypeDefinition
from tracecat.cases.schemas import DEFAULT_CASE_TYPE, CaseTypeRef
from tracecat.db.models import Case, CaseType, CaseTypeVersion
from tracecat.exceptions import TracecatNotFoundError


@dataclass(frozen=True, slots=True)
class PinnedCaseType:
    """One version of a case type, as a case is pinned to it."""

    case_type: CaseType
    version: CaseTypeVersion
    definition: CaseTypeDefinition


def _pinned(case_type: CaseType, version: CaseTypeVersion) -> PinnedCaseType:
    return PinnedCaseType(
        case_type=case_type,
        version=version,
        definition=CaseTypeDefinition.model_validate(version.definition),
    )


async def get_pinned_case_type(
    session: AsyncSession, workspace_id: uuid.UUID, version_id: uuid.UUID
) -> PinnedCaseType:
    """Load the case type version a case points at."""
    row = (
        await session.execute(
            select(CaseType, CaseTypeVersion)
            .join(CaseTypeVersion, CaseTypeVersion.case_type_id == CaseType.id)
            .where(
                CaseTypeVersion.workspace_id == workspace_id,
                CaseTypeVersion.id == version_id,
            )
        )
    ).first()
    if row is None:
        raise TracecatNotFoundError(f"Case type version {version_id} not found")
    return _pinned(row[0], row[1])


async def read_case_type_ref(session: AsyncSession, case: Case) -> CaseTypeRef:
    """Return a case's type as shown on the case. No query for the default type."""
    if case.case_type_version_id is None:
        return DEFAULT_CASE_TYPE
    row = (
        await session.execute(
            select(
                CaseType.ref,
                CaseType.name,
                CaseTypeVersion.version,
                CaseType.icon,
                CaseType.icon_color,
            )
            .join(CaseTypeVersion, CaseTypeVersion.case_type_id == CaseType.id)
            .where(
                CaseTypeVersion.workspace_id == case.workspace_id,
                CaseTypeVersion.id == case.case_type_version_id,
            )
        )
    ).one()
    return CaseTypeRef(
        ref=row[0], name=row[1], version=row[2], icon=row[3], icon_color=row[4]
    )


async def get_case_type_version(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    ref: str,
    version: int | None = None,
) -> PinnedCaseType:
    """Load a case type by ref at ``version``, or at its latest version."""
    wanted = CaseType.latest_version if version is None else sa.literal(version)
    row = (
        await session.execute(
            select(CaseType, CaseTypeVersion)
            .join(CaseTypeVersion, CaseTypeVersion.case_type_id == CaseType.id)
            .where(
                CaseType.workspace_id == workspace_id,
                CaseType.ref == ref,
                CaseTypeVersion.version == wanted,
            )
        )
    ).first()
    if row is None:
        suffix = "" if version is None else f" version {version}"
        raise TracecatNotFoundError(f"Case type '{ref}'{suffix} not found")
    return _pinned(row[0], row[1])
