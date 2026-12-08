"""Two-phase auto-title helpers that keep DB sessions short-lived.

Resolution (`resolve_auto_title_plan`) runs inside the caller's already-open DB
session, so callers can close and release the connection before executing the
outbound LLM call (`generate_session_title_with_target`), then open a short DB
session only when `persist_auto_title` needs to commit a new title.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_registry._internal.exceptions import SecretNotFoundError

from tracecat.agent.llm import (
    LLMCompletionError,
    ResolvedCompletionTarget,
    resolve_default_model_target,
)
from tracecat.agent.session.title_generator import fallback_session_title
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import AgentSession
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.logger import logger

AUTO_TITLE_SERVICE_ID = "tracecat-api"

AUTO_TITLE_EXPECTED_ERRORS = (
    LLMCompletionError,
    SecretNotFoundError,
    TracecatNotFoundError,
    TracecatValidationError,
    ValueError,
)


@dataclass(frozen=True, slots=True)
class AutoTitlePlan:
    """Resolved inputs for completing session auto-titling outside a DB session."""

    session_id: uuid.UUID
    entity_type: str
    prompt: str
    expected_title: str
    role: Role
    service_role: Role
    target: ResolvedCompletionTarget


def build_auto_title_service_role(role: Role) -> Role:
    """Build the internal service role used for auto-title model lookup and calls."""
    return role.model_copy(
        update={
            "type": "service",
            "service_id": AUTO_TITLE_SERVICE_ID,
            "scopes": SERVICE_PRINCIPAL_SCOPES.get(
                AUTO_TITLE_SERVICE_ID,
                frozenset(),
            ),
        }
    )


def validate_auto_title_eligibility(
    agent_session: AgentSession,
    user_prompt: str,
    *,
    expected_title: str,
) -> str | None:
    """Return the trimmed prompt when ``agent_session`` should be auto-titled."""
    entity_type = agent_session.entity_type
    prompt = user_prompt.strip()
    old_title = expected_title

    # Automated workflow sessions already carry the workflow title and display
    # the parent workflow alias/title in the UI, so inline LLM titling is redundant.
    if entity_type == AgentSessionEntity.WORKFLOW:
        logger.debug(
            "session_auto_title_skip",
            session_id=str(agent_session.id),
            entity_type=entity_type,
            prompt_length=len(prompt),
            old_title_length=len(old_title),
            new_title_length=len(agent_session.title),
            reason="workflow_session",
        )
        return None

    if agent_session.title != expected_title:
        logger.info(
            "session_auto_title_skip",
            session_id=str(agent_session.id),
            entity_type=entity_type,
            prompt_length=len(prompt),
            old_title_length=len(old_title),
            new_title_length=len(agent_session.title),
            reason="title_changed_since_scheduling",
        )
        return None

    if not prompt:
        logger.info(
            "session_auto_title_skip",
            session_id=str(agent_session.id),
            entity_type=entity_type,
            prompt_length=0,
            old_title_length=len(old_title),
            new_title_length=0,
            reason="empty_prompt",
        )
        return None

    return prompt


def resolve_final_auto_title(
    *,
    session_id: uuid.UUID,
    entity_type: str,
    prompt: str,
    expected_title: str,
    generated_title: str | None,
) -> tuple[str, bool] | None:
    """Resolve the final title (with fallback) or log why no update is needed."""
    new_title = generated_title
    used_fallback = False
    if not new_title:
        new_title = fallback_session_title(prompt)
        if not new_title:
            logger.info(
                "session_auto_title_skip",
                session_id=str(session_id),
                entity_type=entity_type,
                prompt_length=len(prompt),
                old_title_length=len(expected_title),
                new_title_length=0,
                reason="generation_failed_or_empty",
            )
            return None
        used_fallback = True
        logger.info(
            "session_auto_title_fallback",
            session_id=str(session_id),
            entity_type=entity_type,
            prompt_length=len(prompt),
            old_title_length=len(expected_title),
            new_title_length=len(new_title),
            reason="generation_empty",
        )

    if new_title == expected_title:
        logger.info(
            "session_auto_title_skip",
            session_id=str(session_id),
            entity_type=entity_type,
            prompt_length=len(prompt),
            old_title_length=len(expected_title),
            new_title_length=len(new_title),
            reason="title_unchanged",
        )
        return None

    return new_title, used_fallback


async def resolve_auto_title_plan(
    *,
    session: AsyncSession,
    role: Role,
    agent_session: AgentSession,
    user_prompt: str,
    expected_title: str,
) -> AutoTitlePlan | None:
    """Check auto-title eligibility and resolve the LLM target using ``session``."""
    prompt = validate_auto_title_eligibility(
        agent_session,
        user_prompt,
        expected_title=expected_title,
    )
    if prompt is None:
        return None

    entity_type = agent_session.entity_type
    logger.info(
        "session_auto_title_attempt",
        session_id=str(agent_session.id),
        entity_type=entity_type,
        prompt_length=len(prompt),
        old_title_length=len(expected_title),
    )

    service_role = build_auto_title_service_role(role)
    try:
        target = await resolve_default_model_target(
            session=session,
            role=service_role,
        )
    except AUTO_TITLE_EXPECTED_ERRORS as e:
        logger.warning(
            "session_auto_title_failure",
            session_id=str(agent_session.id),
            entity_type=entity_type,
            prompt_length=len(prompt),
            old_title_length=len(expected_title),
            error=str(e),
            error_type=type(e).__name__,
        )
        return None

    return AutoTitlePlan(
        session_id=agent_session.id,
        entity_type=entity_type,
        prompt=prompt,
        expected_title=expected_title,
        role=role,
        service_role=service_role,
        target=target,
    )


async def persist_auto_title(
    *,
    session: AsyncSession,
    workspace_id: uuid.UUID,
    session_id: uuid.UUID,
    entity_type: str,
    prompt_length: int,
    expected_title: str,
    new_title: str,
    used_fallback: bool,
    agent_session: AgentSession | None = None,
) -> str | None:
    """Persist ``new_title`` with a compare-and-set guard on ``expected_title``."""
    try:
        result = await session.execute(
            update(AgentSession)
            .where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == workspace_id,
                AgentSession.title == expected_title,
            )
            .values(title=new_title)
            .returning(AgentSession.id)
        )
        await session.commit()
    except SQLAlchemyError as e:
        await session.rollback()
        logger.warning(
            "session_auto_title_failure",
            session_id=str(session_id),
            entity_type=entity_type,
            prompt_length=prompt_length,
            old_title_length=len(expected_title),
            new_title_length=len(new_title),
            error=str(e),
            error_type=type(e).__name__,
        )
        return None

    updated_session_id = result.scalar_one_or_none()
    if updated_session_id is not None:
        if agent_session is not None:
            agent_session.title = new_title
        logger.info(
            "session_auto_title_success",
            session_id=str(session_id),
            entity_type=entity_type,
            prompt_length=prompt_length,
            old_title_length=len(expected_title),
            new_title_length=len(new_title),
            used_fallback=used_fallback,
        )
        return new_title

    current_title_length = len(new_title)
    if agent_session is not None:
        await session.refresh(agent_session)
        current_title_length = len(agent_session.title)
    logger.info(
        "session_auto_title_skip",
        session_id=str(session_id),
        entity_type=entity_type,
        prompt_length=prompt_length,
        old_title_length=len(expected_title),
        new_title_length=current_title_length,
        reason="compare_and_set_guard_failed",
    )
    return None
