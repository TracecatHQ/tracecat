"""The hooks ``tracecat.cases`` calls into triage.

Kept free of imports from ``tracecat.cases.service`` so the case service can
import this module without a cycle.
"""

from __future__ import annotations

import uuid
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import CaseTriage, CaseTriageSettings
from tracecat.db.session_events import AfterCommitQueue
from tracecat.exceptions import TracecatValidationError
from tracecat.triage import dispatch
from tracecat.triage.enums import TriageStatus, TriageTrigger

PAYLOAD_REQUIRED_MESSAGE = (
    "This workspace requires a payload on every new case. Provide a non-empty payload."
)


async def get_settings_row(
    session: AsyncSession, workspace_id: uuid.UUID
) -> CaseTriageSettings | None:
    """The workspace's triage settings row, or None while it uses the defaults."""
    return await session.scalar(
        sa.select(CaseTriageSettings).where(
            CaseTriageSettings.workspace_id == workspace_id
        )
    )


async def payload_required(session: AsyncSession, workspace_id: uuid.UUID) -> bool:
    """Whether new cases in the workspace must carry a payload."""
    required = await session.scalar(
        sa.select(CaseTriageSettings.require_payload).where(
            CaseTriageSettings.workspace_id == workspace_id
        )
    )
    return bool(required)


async def ensure_payload_allowed(
    session: AsyncSession, workspace_id: uuid.UUID, payload: dict[str, Any] | None
) -> None:
    """Reject a new case without a payload when the workspace requires one.

    Raises:
        TracecatValidationError: The setting is on and the payload is empty.
    """
    if payload:
        return
    if await payload_required(session, workspace_id):
        raise TracecatValidationError(PAYLOAD_REQUIRED_MESSAGE)


async def enqueue_triage(
    session: AsyncSession,
    role: Role,
    case_id: uuid.UUID,
    trigger: TriageTrigger,
) -> bool:
    """Mark the case's triage pending and start its run once the caller commits.

    Does not commit. Does nothing when the workspace has no triage agent
    preset, or for a payload change when re-triage on payload change is off.

    Returns:
        Whether a run was queued.
    """
    if (workspace_id := role.workspace_id) is None:
        return False
    settings = await get_settings_row(session, workspace_id)
    if settings is None or settings.agent_preset_id is None:
        return False
    if (
        trigger is TriageTrigger.PAYLOAD_CHANGED
        and not settings.retriage_on_payload_change
    ):
        return False

    values = {
        "status": TriageStatus.PENDING.value,
        "trigger": trigger.value,
        "agent_preset_id": settings.agent_preset_id,
        "error": None,
    }
    await session.execute(
        pg_insert(CaseTriage)
        .values(workspace_id=workspace_id, case_id=case_id, **values)
        .on_conflict_do_update(
            constraint="uq_case_triage_case",
            set_={**values, "updated_at": sa.func.now()},
        )
    )
    AfterCommitQueue.of(session).add(
        lambda: dispatch.dispatch_triage(role, case_id, trigger)
    )
    return True
