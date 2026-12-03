"""Guards for resources that case types name.

Depends only on the database models, so the tables, case fields and response
actions services can import it without a cycle.
"""

from __future__ import annotations

import uuid
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import CaseType, CaseTypeVersion, ResponseAction
from tracecat.exceptions import TracecatConflictError

MAX_REFERENCED_BY = 20


class CaseTypeErrorCode(StrEnum):
    IN_USE = "case_type_in_use"
    REFERENCED = "referenced_by_case_type"


class CaseTypeReferenceKind(StrEnum):
    """Keys of ``CaseTypeDefinition`` that name other workspace resources."""

    FIELD = "fields"
    TABLE = "tables"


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


async def workflow_case_types(
    session: AsyncSession, workspace_id: uuid.UUID, workflow_id: uuid.UUID
) -> list[str]:
    """Names of the case types whose latest version runs a workflow's response action."""
    action_ids = await session.scalars(
        select(ResponseAction.id).where(
            ResponseAction.workspace_id == workspace_id,
            ResponseAction.workflow_id == workflow_id,
        )
    )
    names: set[str] = set()
    for action_id in action_ids.all():
        names.update(await response_action_case_types(session, workspace_id, action_id))
    return sorted(names)
