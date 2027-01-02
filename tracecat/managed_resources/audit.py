"""Audit events for content pack changes, delivered to the customer's log.

The content pack changes resources in a customer workspace without a user
acting, so the actor in the organization's audit log is "Tracecat".
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.audit.service import AuditService
from tracecat.audit.types import AuditAction, AuditMetadata, AuditResourceType
from tracecat.auth.types import Role
from tracecat.logger import logger

TRACECAT_ACTOR_ID = uuid.UUID("7a5c0000-0000-4000-8000-000000000001")
"""Stable actor id standing for Tracecat in customer audit logs."""

TRACECAT_ACTOR_LABEL = "Tracecat"


async def audit_content_pack_event(
    session: AsyncSession,
    *,
    resource_type: AuditResourceType,
    action: AuditAction,
    target_organization_id: uuid.UUID,
    target_workspace_id: uuid.UUID,
    data: AuditMetadata | None = None,
) -> None:
    """Deliver an audit event with "Tracecat" as the actor; never fail the caller."""
    role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=target_organization_id,
        workspace_id=target_workspace_id,
        user_id=TRACECAT_ACTOR_ID,
    )
    try:
        await AuditService(session, role=role, audit_sink="organization").create_event(
            resource_type=resource_type,
            action=action,
            data=data,
            actor_label=TRACECAT_ACTOR_LABEL,
            include_ip_address=False,
            include_user_agent=False,
        )
    except Exception as e:
        logger.opt(exception=e).warning(
            "Could not deliver content pack audit event",
            resource_type=resource_type,
            action=action,
        )
