"""Case type reads that depend only on the database models.

The cases, case fields and tables services use these, and the case types
service imports those services, so the shared reads live below both.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.case_types.schemas import CaseTypeDefinition
from tracecat.db.models import CaseType, CaseTypeVersion
from tracecat.exceptions import TracecatConflictError, TracecatNotFoundError

MAX_REFERENCED_BY = 20


class CaseTypeErrorCode(StrEnum):
    IN_USE = "case_type_in_use"
    REFERENCED = "referenced_by_case_type"


class CaseTypeReferenceKind(StrEnum):
    """Keys of ``CaseTypeDefinition`` that name other workspace resources."""

    FIELD = "fields"
    TABLE = "tables"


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


async def get_case_type_version(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    name: str,
    version: int | None = None,
) -> PinnedCaseType:
    """Load a case type by name at ``version``, or at its latest version."""
    wanted = CaseType.latest_version if version is None else sa.literal(version)
    row = (
        await session.execute(
            select(CaseType, CaseTypeVersion)
            .join(CaseTypeVersion, CaseTypeVersion.case_type_id == CaseType.id)
            .where(
                CaseType.workspace_id == workspace_id,
                CaseType.name == name,
                CaseTypeVersion.version == wanted,
            )
        )
    ).first()
    if row is None:
        suffix = "" if version is None else f" version {version}"
        raise TracecatNotFoundError(f"Case type '{name}'{suffix} not found")
    return _pinned(row[0], row[1])


async def ensure_not_referenced(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    kind: CaseTypeReferenceKind,
    name: str,
) -> None:
    """Refuse to delete or rename a field or table a case type uses.

    Only the latest version of each type counts: it is what new cases get. A
    case pinned to an older version simply stops showing a resource that is
    gone.

    Raises:
        TracecatConflictError: With the names of the case types in ``detail``.
    """
    names = (
        await session.scalars(
            select(CaseType.name)
            .join(
                CaseTypeVersion,
                sa.and_(
                    CaseTypeVersion.case_type_id == CaseType.id,
                    CaseTypeVersion.version == CaseType.latest_version,
                ),
            )
            .where(
                CaseType.workspace_id == workspace_id,
                CaseTypeVersion.definition.contains({kind.value: [name]}),
            )
            .order_by(CaseType.name)
            .limit(MAX_REFERENCED_BY)
        )
    ).all()
    if names:
        noun = "Case field" if kind is CaseTypeReferenceKind.FIELD else "Table"
        raise TracecatConflictError(
            f"{noun} '{name}' is used by case types: {', '.join(names)}",
            detail={
                "code": CaseTypeErrorCode.REFERENCED.value,
                "referenced_by": list(names),
            },
        )


async def response_action_case_types(
    session: AsyncSession, workspace_id: uuid.UUID, response_action_id: uuid.UUID
) -> list[str]:
    """Names of the case types whose latest version runs a response action."""
    target = str(response_action_id)
    task = {"response_action": target}
    return list(
        (
            await session.scalars(
                select(CaseType.name)
                .join(
                    CaseTypeVersion,
                    sa.and_(
                        CaseTypeVersion.case_type_id == CaseType.id,
                        CaseTypeVersion.version == CaseType.latest_version,
                    ),
                )
                .where(
                    CaseType.workspace_id == workspace_id,
                    sa.or_(
                        CaseTypeVersion.definition.contains({"tasks": [task]}),
                        CaseTypeVersion.definition.contains(
                            {"task_groups": [{"tasks": [task]}]}
                        ),
                    ),
                )
                .order_by(CaseType.name)
                .limit(MAX_REFERENCED_BY)
            )
        ).all()
    )
