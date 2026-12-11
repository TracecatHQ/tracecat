"""Shared SQLAlchemy query builders for workflow list and directory endpoints."""

from __future__ import annotations

import uuid
from typing import Any

import sqlalchemy as sa
from sqlalchemy import and_, select
from sqlalchemy.orm import raiseload, selectinload

from tracecat.db.models import (
    CaseTrigger,
    Schedule,
    Webhook,
    Workflow,
    WorkflowDefinition,
)


def build_latest_definition_subquery(workspace_id: uuid.UUID) -> sa.Subquery:
    """Build a workspace-scoped subquery returning each workflow's max version."""
    return (
        select(
            WorkflowDefinition.workflow_id.label("workflow_id"),
            sa.func.max(WorkflowDefinition.version).label("latest_version"),
        )
        .where(
            WorkflowDefinition.workspace_id == workspace_id,
            WorkflowDefinition.workflow_id.is_not(None),
        )
        .group_by(WorkflowDefinition.workflow_id)
        .subquery()
    )


def build_schedule_summary_subqueries(
    workspace_id: uuid.UUID,
) -> tuple[sa.Subquery, sa.Subquery]:
    """Build workspace-scoped schedule count and preview subqueries."""
    schedule_count_subq = (
        select(
            Schedule.workflow_id.label("workflow_id"),
            sa.func.count(Schedule.id).label("online_schedule_count"),
        )
        .where(
            Schedule.workspace_id == workspace_id,
            Schedule.status == "online",
        )
        .group_by(Schedule.workflow_id)
        .subquery()
    )

    ranked_schedule_subq = (
        select(
            Schedule.workflow_id.label("workflow_id"),
            Schedule.cron.label("schedule_cron"),
            Schedule.every.label("schedule_every"),
            sa.func.row_number()
            .over(
                partition_by=Schedule.workflow_id,
                order_by=(
                    sa.case((Schedule.status == "online", 0), else_=1).asc(),
                    Schedule.updated_at.desc(),
                    Schedule.id.desc(),
                ),
            )
            .label("row_num"),
        )
        .where(Schedule.workspace_id == workspace_id)
        .subquery()
    )

    schedule_preview_subq = (
        select(
            ranked_schedule_subq.c.workflow_id,
            ranked_schedule_subq.c.schedule_cron,
            ranked_schedule_subq.c.schedule_every,
        )
        .where(ranked_schedule_subq.c.row_num == 1)
        .subquery()
    )

    return schedule_count_subq, schedule_preview_subq


def build_webhook_summary_subquery(workspace_id: uuid.UUID) -> sa.Subquery:
    """Build a workspace-scoped webhook active-status summary subquery."""
    return (
        select(
            Webhook.workflow_id.label("workflow_id"),
            sa.func.bool_or(Webhook.status == "online").label("webhook_active"),
        )
        .where(Webhook.workspace_id == workspace_id)
        .group_by(Webhook.workflow_id)
        .subquery()
    )


def build_workflow_listing_stmt(workspace_id: uuid.UUID) -> sa.Select[Any]:
    """Build the shared workflow listing query with latest definition and triggers.

    All summary subqueries and outer joins are scoped to ``workspace_id`` without
    redundant UUID casts so PostgreSQL can use workspace-prefixed indexes (such as
    ``ix_workflow_definition_workspace_id_workflow_id_version``). Relationship
    loading is locked to ``Workflow.tags`` via ``raiseload("*")`` to prevent
    ``Workflow``'s default ``lazy="selectin"`` cascades from loading actions and
    trigger rows that list endpoints discard.
    """
    latest_defn_subq = build_latest_definition_subquery(workspace_id)
    schedule_count_subq, schedule_preview_subq = build_schedule_summary_subqueries(
        workspace_id
    )
    webhook_summary_subq = build_webhook_summary_subquery(workspace_id)

    return (
        select(
            Workflow,
            WorkflowDefinition.id,
            WorkflowDefinition.version,
            WorkflowDefinition.created_at,
            webhook_summary_subq.c.webhook_active,
            CaseTrigger.event_types.label("case_trigger_event_types"),
            schedule_count_subq.c.online_schedule_count,
            schedule_preview_subq.c.schedule_cron,
            schedule_preview_subq.c.schedule_every,
        )
        .where(Workflow.workspace_id == workspace_id)
        .outerjoin(
            latest_defn_subq,
            Workflow.id == latest_defn_subq.c.workflow_id,
        )
        .outerjoin(
            WorkflowDefinition,
            and_(
                WorkflowDefinition.workspace_id == workspace_id,
                WorkflowDefinition.workflow_id == latest_defn_subq.c.workflow_id,
                WorkflowDefinition.version == latest_defn_subq.c.latest_version,
            ),
        )
        .outerjoin(
            CaseTrigger,
            and_(
                CaseTrigger.workspace_id == workspace_id,
                CaseTrigger.workflow_id == Workflow.id,
                CaseTrigger.status == "online",
            ),
        )
        .outerjoin(
            webhook_summary_subq,
            Workflow.id == webhook_summary_subq.c.workflow_id,
        )
        .outerjoin(
            schedule_count_subq,
            Workflow.id == schedule_count_subq.c.workflow_id,
        )
        .outerjoin(
            schedule_preview_subq,
            Workflow.id == schedule_preview_subq.c.workflow_id,
        )
        .options(raiseload("*"), selectinload(Workflow.tags))
    )
