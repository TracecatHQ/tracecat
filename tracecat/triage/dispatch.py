"""Starts the triage run for a case.

The service layer calls ``dispatch_triage`` after the ``case_triage`` row is
committed as pending. The run is a Temporal workflow, one per case, started
by name so this module stays free of the agent stack: ``tracecat.cases``
imports it through ``tracecat.triage.hooks``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from temporalio.common import WorkflowIDReusePolicy

from tracecat import config
from tracecat.auth.types import Role
from tracecat.db.engine import get_async_session_context_manager
from tracecat.db.models import CaseTriage
from tracecat.dsl.client import get_temporal_client
from tracecat.dsl.common import RETRY_POLICIES
from tracecat.logger import logger
from tracecat.temporal.fairness import org_priority
from tracecat.triage.agent.schemas import (
    CASE_TRIAGE_WORKFLOW,
    REQUEST_TRIAGE_PASS_SIGNAL,
    CaseTriageWorkflowInput,
    case_triage_workflow_id,
    triage_run_role,
)
from tracecat.triage.enums import TriageStatus, TriageTrigger

_MAX_STORED_ERROR_LENGTH = 2_000


async def _record_startup_failure(
    role: Role, case_id: uuid.UUID, error: Exception
) -> None:
    message = str(error).strip() or type(error).__name__
    async with get_async_session_context_manager() as session:
        await session.execute(
            sa.update(CaseTriage)
            .where(
                CaseTriage.case_id == case_id,
                CaseTriage.workspace_id == role.workspace_id,
                CaseTriage.status == TriageStatus.PENDING.value,
            )
            .values(
                status=TriageStatus.FAILED.value,
                error=message[:_MAX_STORED_ERROR_LENGTH],
                completed_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def dispatch_triage(
    role: Role, case_id: uuid.UUID, trigger: TriageTrigger
) -> None:
    """Start the triage run of a case whose ``case_triage`` row is pending.

    Signal-with-start on the case's one workflow ID: with no run in flight
    this starts one; with a run in flight it records that another pass is
    needed, and the running workflow makes that pass when the current one
    ends. Either way at most one agent run per case is active.

    A failure to reach Temporal is stored on ``case_triage`` and not raised,
    so the case write that triggered triage still succeeds.
    """
    try:
        client = await get_temporal_client()
        await client.start_workflow(
            CASE_TRIAGE_WORKFLOW,
            CaseTriageWorkflowInput(role=triage_run_role(role), case_id=case_id),
            id=case_triage_workflow_id(case_id),
            task_queue=config.TRACECAT__AGENT_QUEUE,
            priority=org_priority(role.organization_id),
            retry_policy=RETRY_POLICIES["workflow:fail_fast"],
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            start_signal=REQUEST_TRIAGE_PASS_SIGNAL,
        )
    except Exception as startup_error:
        logger.exception(
            "Failed to start case triage workflow",
            case_id=str(case_id),
            workspace_id=str(role.workspace_id),
            trigger=trigger.value,
        )
        try:
            await _record_startup_failure(role, case_id, startup_error)
        except Exception:
            logger.exception(
                "Failed to persist case triage startup failure",
                case_id=str(case_id),
                workspace_id=str(role.workspace_id),
            )
        return
    logger.info(
        "Case triage requested",
        case_id=str(case_id),
        workspace_id=str(role.workspace_id),
        trigger=trigger.value,
    )
