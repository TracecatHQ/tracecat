"""Guards for resources that case types name.

Depends only on the database models, so the tables, case fields and response
actions services can import it without a cycle.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from tracecat.db.models import CaseType, CaseTypeVersion, ResponseAction
from tracecat.exceptions import TracecatConflictError
from tracecat.response_actions.enums import ResponseActionErrorCode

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
        TracecatConflictError: With the refs of the case types in ``detail``.
    """
    names = (
        await session.scalars(
            select(CaseType.ref)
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
            .order_by(CaseType.ref)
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
    """Refs of the case types whose latest version runs a response action."""
    target = str(response_action_id)
    task = {"response_action": target}
    return list(
        (
            await session.scalars(
                select(CaseType.ref)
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
                .order_by(CaseType.ref)
                .limit(MAX_REFERENCED_BY)
            )
        ).all()
    )


async def _ensure_workflows_not_revert_actions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    workflow_ids: Sequence[uuid.UUID],
    *,
    show_names: bool,
    deleted_with: Sequence[uuid.UUID],
) -> None:
    """Refuse to delete workflows whose response action reverts another.

    Response actions deleted along with these workflows, or with the
    ``deleted_with`` ones, do not count.

    Raises:
        TracecatConflictError: With the refs of the response actions that
            would lose their revert action in ``detail`` when ``show_names``
            is set.
    """
    revert_action = aliased(ResponseAction)
    refs = (
        await session.scalars(
            select(ResponseAction.ref)
            .join(revert_action, ResponseAction.revert_action_id == revert_action.id)
            .where(
                ResponseAction.workspace_id == workspace_id,
                revert_action.workflow_id.in_(workflow_ids),
                sa.or_(
                    ResponseAction.workflow_id.is_(None),
                    ResponseAction.workflow_id.not_in([*workflow_ids, *deleted_with]),
                ),
            )
            .order_by(ResponseAction.ref)
            .limit(MAX_REFERENCED_BY)
        )
    ).all()
    if not refs:
        return
    detail: dict[str, str | list[str]] = {
        "code": ResponseActionErrorCode.REVERTS_ANOTHER.value
    }
    if not show_names:
        raise TracecatConflictError(
            "Workflow is the revert action of a response action", detail=detail
        )
    raise TracecatConflictError(
        f"Workflow is the revert action of response actions: {', '.join(refs)}",
        detail={**detail, "referenced_by": list(refs)},
    )


async def ensure_workflows_not_referenced(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    workflow_ids: Sequence[uuid.UUID],
    *,
    show_names: bool,
    deleted_with: Sequence[uuid.UUID] = (),
) -> None:
    """Refuse to delete workflows whose response action is still needed.

    Deleting a workflow cascades to its response action, which new cases of a
    case type that runs it still need, as does a response action it reverts.

    Args:
        show_names: Whether the caller may read cases. The case type names are
            left out of the error otherwise.
        deleted_with: Workflows the caller deletes after these. A response
            action of theirs may keep one of these as its revert action.

    Raises:
        TracecatConflictError: With the case type names, or the refs of the
            response actions it reverts, in ``detail`` when ``show_names``
            is set.
    """
    if not workflow_ids:
        return
    action_ids = await session.scalars(
        select(ResponseAction.id).where(
            ResponseAction.workspace_id == workspace_id,
            ResponseAction.workflow_id.in_(workflow_ids),
        )
    )
    names: set[str] = set()
    for action_id in action_ids.all():
        names.update(await response_action_case_types(session, workspace_id, action_id))
    if not names:
        await _ensure_workflows_not_revert_actions(
            session,
            workspace_id,
            workflow_ids,
            show_names=show_names,
            deleted_with=deleted_with,
        )
        return
    detail: dict[str, str | list[str]] = {"code": CaseTypeErrorCode.REFERENCED.value}
    if not show_names:
        raise TracecatConflictError("Workflow is used by a case type", detail=detail)
    referenced_by = sorted(names)
    raise TracecatConflictError(
        f"Workflow is used by case types: {', '.join(referenced_by)}",
        detail={**detail, "referenced_by": referenced_by},
    )
