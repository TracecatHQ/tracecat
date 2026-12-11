"""PostgreSQL Row-Level Security (RLS) context management.

This module provides functions to set and clear RLS context variables in PostgreSQL
sessions, enabling database-level multi-tenancy isolation.

RLS works by setting PostgreSQL session variables that are checked by row security
policies attached to tables. When a query is executed, PostgreSQL automatically
filters rows based on whether the current session's context matches the row's
organization_id or workspace_id.

Key features:
- Uses transaction-local `set_config(..., true)` settings (connection pool safe)
- Supports explicit bypassing via app.rls_bypass for privileged operations
- Integrates with ctx_role context variable for automatic context propagation
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import sqlalchemy.orm
from sqlalchemy import event, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.sql.elements import TextClause

from tracecat import config
from tracecat.audit.rls import audit_rls_violation
from tracecat.contexts import ctx_role
from tracecat.exceptions import TracecatRLSViolationError
from tracecat.logger import logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import InstrumentedAttribute

    from tracecat.auth.types import Role


class _RlsModel(Protocol):
    """SQLAlchemy model class checked by explicit RLS access helpers."""

    @property
    def __tablename__(self) -> str: ...

    @property
    def id(self) -> InstrumentedAttribute[uuid.UUID]: ...


# PostgreSQL session variable names for RLS context
RLS_VAR_ORG_ID = "app.current_org_id"
RLS_VAR_WORKSPACE_ID = "app.current_workspace_id"
RLS_VAR_USER_ID = "app.current_user_id"
RLS_VAR_BYPASS = "app.rls_bypass"

RLS_BYPASS_ON = "on"
RLS_BYPASS_OFF = "off"
RLS_UNSET_VALUE = ""

_RLS_CONTEXT_INFO_KEY = "tracecat_rls_context"
_RLS_APPLIED_CONTEXT_INFO_KEY = "tracecat_rls_applied_context"


@dataclass(frozen=True, slots=True)
class _RLSContext:
    """Session-level RLS context cached for transaction re-application."""

    org_id: str | None
    workspace_id: str | None
    user_id: str | None
    bypass: bool


def is_rls_enabled() -> bool:
    """Check if RLS checks should be treated as enabled in application logic.

    Primary source of truth is TRACECAT__RLS_MODE.
    """
    return config.TRACECAT__RLS_MODE != config.RLSMode.OFF


def is_rls_mode_off() -> bool:
    """Check whether runtime RLS mode is OFF."""
    return config.TRACECAT__RLS_MODE == config.RLSMode.OFF


def is_rls_mode_shadow() -> bool:
    """Check whether runtime RLS mode is SHADOW."""
    return config.TRACECAT__RLS_MODE == config.RLSMode.SHADOW


def is_rls_mode_enforce() -> bool:
    """Check whether runtime RLS mode is ENFORCE."""
    return config.TRACECAT__RLS_MODE == config.RLSMode.ENFORCE


def _normalize_rls_context(
    *,
    org_id: uuid.UUID | str | None,
    workspace_id: uuid.UUID | str | None,
    user_id: uuid.UUID | str | None,
    bypass: bool,
) -> _RLSContext:
    return _RLSContext(
        org_id=str(org_id) if org_id else None,
        workspace_id=str(workspace_id) if workspace_id else None,
        user_id=str(user_id) if user_id else None,
        bypass=bypass,
    )


def _cache_rls_context(session: AsyncSession, context: _RLSContext) -> None:
    """Store RLS context on the sync session so event hooks can reapply it."""
    session.sync_session.info[_RLS_CONTEXT_INFO_KEY] = context


def _clear_applied_rls_context(session: sqlalchemy.orm.Session) -> None:
    """Drop the active-transaction applied RLS marker so the next apply runs."""
    info = session.info
    if isinstance(info, dict):
        info.pop(_RLS_APPLIED_CONTEXT_INFO_KEY, None)


_RLS_CONTEXT_SQL = text(
    f"""
    SELECT
        set_config('{RLS_VAR_BYPASS}', :bypass, true),
        set_config('{RLS_VAR_ORG_ID}', :org_id, true),
        set_config('{RLS_VAR_WORKSPACE_ID}', :workspace_id, true),
        set_config('{RLS_VAR_USER_ID}', :user_id, true)
    """
)


def _build_rls_context_params(context: _RLSContext) -> dict[str, str]:
    return {
        "bypass": RLS_BYPASS_ON if context.bypass else RLS_BYPASS_OFF,
        "org_id": context.org_id if context.org_id is not None else RLS_UNSET_VALUE,
        "workspace_id": context.workspace_id
        if context.workspace_id is not None
        else RLS_UNSET_VALUE,
        "user_id": context.user_id if context.user_id is not None else RLS_UNSET_VALUE,
    }


def _apply_rls_context_sync(connection: Connection, context: _RLSContext) -> None:
    """Apply context for the current transaction on a sync SQLAlchemy connection."""
    connection.execute(_RLS_CONTEXT_SQL, _build_rls_context_params(context))


def enable_migration_rls_bypass(connection: Connection) -> None:
    """Turn on the RLS bypass for the rest of a migration connection's session.

    Dynamic workspace tables FORCE row level security, so their owner is
    filtered by the policy too. Alembic never goes through the request session
    hooks, so without this a migration that reads those tables sees no rows.
    The setting is session-level (`is_local=false`) so it holds across every
    migration transaction. Only call it on direct, unpooled connections: a
    session-level setting would leak to other clients through a transaction
    pooler.
    """
    connection.execute(
        text(f"SELECT set_config('{RLS_VAR_BYPASS}', '{RLS_BYPASS_ON}', false)")
    )


async def _apply_rls_context_async(
    session: AsyncSession,
    context: _RLSContext,
) -> None:
    """Apply context for the current transaction on an async SQLAlchemy session."""
    await session.execute(_RLS_CONTEXT_SQL, _build_rls_context_params(context))


_RAW_GUC_MUTATION_RE = re.compile(
    r'\b(?:set_config|set\s+(?:local\s+|session\s+)?"?app\.|reset\s+"?app\.)',
    re.IGNORECASE,
)


@event.listens_for(sqlalchemy.orm.Session, "do_orm_execute")
def _clear_applied_rls_context_on_raw_guc_write(
    orm_execute_state: sqlalchemy.orm.ORMExecuteState,
) -> Any:
    """Drop the applied RLS marker if raw SQL mutates PostgreSQL GUCs.

    Catches both literal (``set_config('app.rls_bypass', ...)``) and
    parameterized (``set_config(:name, :value, true)``) raw writes executed
    directly on a session outside ``set_rls_context``. Clears both before and
    after statement execution (via ``invoke_statement``) so a raw GUC write
    that triggers SQLAlchemy autobegin (and therefore ``after_begin``) still
    leaves the marker cleared once the raw SQL completes.
    """
    statement = orm_execute_state.statement
    if statement is _RLS_CONTEXT_SQL or not isinstance(statement, TextClause):
        return None
    if not _RAW_GUC_MUTATION_RE.search(statement.text):
        return None
    _clear_applied_rls_context(orm_execute_state.session)
    try:
        return orm_execute_state.invoke_statement()
    finally:
        _clear_applied_rls_context(orm_execute_state.session)


@event.listens_for(sqlalchemy.orm.Session, "after_begin")
def _reapply_rls_context_after_begin(
    session: sqlalchemy.orm.Session,
    transaction: sqlalchemy.orm.SessionTransaction,
    connection: Connection,
) -> None:
    """Reapply cached RLS context whenever a new transaction begins."""
    _clear_applied_rls_context(session)
    context = session.info.get(_RLS_CONTEXT_INFO_KEY)
    if not isinstance(context, _RLSContext):
        return
    _apply_rls_context_sync(connection, context)
    if isinstance(session.info, dict) and not transaction.nested:
        session.info[_RLS_APPLIED_CONTEXT_INFO_KEY] = context


@event.listens_for(sqlalchemy.orm.Session, "after_commit")
def _clear_applied_rls_context_after_commit(session: sqlalchemy.orm.Session) -> None:
    """Clear applied RLS marker when a top-level transaction commits."""
    _clear_applied_rls_context(session)


@event.listens_for(sqlalchemy.orm.Session, "after_soft_rollback")
def _clear_applied_rls_context_after_rollback(
    session: sqlalchemy.orm.Session,
    previous_transaction: sqlalchemy.orm.SessionTransaction,  # noqa: ARG001
) -> None:
    """Clear applied RLS marker on top-level or savepoint rollback.

    PostgreSQL reverts ``set_config(..., true)`` on ``ROLLBACK TO SAVEPOINT``,
    so any subsequent ``set_rls_context`` in the outer transaction must execute.
    """
    _clear_applied_rls_context(session)


@event.listens_for(sqlalchemy.orm.Session, "after_transaction_end")
def _clear_applied_rls_context_after_transaction_end(
    session: sqlalchemy.orm.Session,
    transaction: sqlalchemy.orm.SessionTransaction,
) -> None:
    """Clear applied RLS marker when a savepoint or top-level transaction ends."""
    if transaction.nested or not session.in_transaction():
        _clear_applied_rls_context(session)


async def set_rls_context(
    session: AsyncSession,
    org_id: uuid.UUID | str | None,
    workspace_id: uuid.UUID | str | None,
    user_id: uuid.UUID | str | None = None,
    *,
    bypass: bool = False,
) -> None:
    """Set RLS context variables in the PostgreSQL session.

    Uses transaction-local settings (`set_config(..., true)`) to scope values to
    the current transaction, making it safe for use with connection pooling.

    Invariant for deduplication: all top-level transaction mutations of
    ``app.rls_*`` / ``app.current_*`` GUCs on request sessions must go through
    ``set_rls_context``. Any raw ``SELECT set_config('app.rls_*', ..., true)``
    escape hatch (such as ``managed_sns`` / ``managed_resources`` guards) must
    remain scoped inside a savepoint (``session.begin_nested()``) so
    ``after_soft_rollback`` / ``after_transaction_end`` clears the applied
    context marker before the outer transaction continues.

    Args:
        session: The SQLAlchemy async session
        org_id: Organization ID to set. None removes tenant org scope.
        workspace_id: Workspace ID to set. None removes tenant workspace scope.
        user_id: Optional user ID for audit purposes
        bypass: Whether to bypass tenant filtering in RLS policies.
    """
    context = _normalize_rls_context(
        org_id=org_id,
        workspace_id=workspace_id,
        user_id=user_id,
        bypass=bypass,
    )

    info = session.sync_session.info
    in_transaction = session.in_transaction() is True
    in_nested = session.in_nested_transaction() is True
    if (
        isinstance(info, dict)
        and in_transaction
        and not in_nested
        and info.get(_RLS_APPLIED_CONTEXT_INFO_KEY) == context
        and info.get(_RLS_CONTEXT_INFO_KEY) == context
    ):
        logger.trace(
            "Skipping unchanged RLS context in active transaction",
            org_id=context.org_id,
            workspace_id=context.workspace_id,
            user_id=context.user_id,
            bypass=context.bypass,
        )
        return

    logger.trace(
        "Setting RLS context",
        org_id=context.org_id,
        workspace_id=context.workspace_id,
        user_id=context.user_id,
        bypass=context.bypass,
    )

    # Suppress the ``after_begin`` listener during this explicit apply: if the
    # session has no active transaction yet, ``session.execute`` begins one and
    # would otherwise fire ``_reapply_rls_context_after_begin`` right before
    # executing the exact same ``SELECT set_config(...)`` a second time.
    if isinstance(info, dict):
        info.pop(_RLS_CONTEXT_INFO_KEY, None)
        info.pop(_RLS_APPLIED_CONTEXT_INFO_KEY, None)
    try:
        await _apply_rls_context_async(session, context)
    finally:
        _cache_rls_context(session, context)

    # Only mark as applied in PostgreSQL after execute succeeds outside a
    # savepoint (savepoint rollback reverts transaction-local set_config).
    if (
        isinstance(info, dict)
        and session.in_transaction() is True
        and session.in_nested_transaction() is False
    ):
        info[_RLS_APPLIED_CONTEXT_INFO_KEY] = context


async def set_rls_context_from_role(
    session: AsyncSession,
    role: Role | None = None,
) -> None:
    """Set RLS context from a Role object or the current ctx_role.

    If role is None, reads from ctx_role context variable. If neither is available,
    sets deny-by-default context (`app.rls_bypass=off` and no tenant IDs).

    Args:
        session: The SQLAlchemy async session
        role: Optional Role object. If None, reads from ctx_role.
    """
    # Try to get role from argument or context
    effective_role = role or ctx_role.get()

    if effective_role is None:
        logger.trace("No role context, setting RLS deny-default context")
        await set_rls_context(
            session,
            org_id=None,
            workspace_id=None,
            user_id=None,
            bypass=False,
        )
        return

    if effective_role.is_platform_superuser:
        logger.trace(
            "Platform superuser context, enabling RLS bypass",
            user_id=str(effective_role.user_id) if effective_role.user_id else None,
        )
        await set_rls_context(
            session,
            org_id=None,
            workspace_id=None,
            user_id=effective_role.user_id,
            bypass=True,
        )
        return

    await set_rls_context(
        session,
        org_id=effective_role.organization_id,
        workspace_id=effective_role.workspace_id,
        user_id=effective_role.user_id,
        bypass=False,
    )


async def clear_rls_context(session: AsyncSession) -> None:
    """Clear RLS context variables and enforce deny-by-default mode.

    Args:
        session: The SQLAlchemy async session
    """
    logger.trace("Clearing RLS context")
    await set_rls_context(
        session,
        org_id=None,
        workspace_id=None,
        user_id=None,
        bypass=False,
    )


async def verify_rls_access(
    session: AsyncSession,
    table_class: _RlsModel,
    record_id: uuid.UUID,
) -> bool:
    """Check if a record is accessible under the current RLS context.

    PostgreSQL RLS returns empty results (not errors) when access is denied.
    This function explicitly checks if a record can be accessed.

    Args:
        session: The SQLAlchemy async session
        table_class: The SQLAlchemy model class for the table
        record_id: The primary key (id) of the record to check

    Returns:
        True if the record is accessible, False otherwise
    """
    # Try to fetch the record under current RLS context
    # If RLS blocks access, the query returns None
    result = await session.execute(
        select(table_class.id).where(table_class.id == record_id)
    )
    return result.scalar_one_or_none() is not None


async def require_rls_access(
    session: AsyncSession,
    table_class: _RlsModel,
    record_id: uuid.UUID,
    operation: str = "access",
) -> None:
    """Require that a record is accessible under the current RLS context.

    Raises TracecatRLSViolationError if the record cannot be accessed.
    Use this for explicit access checks on sensitive operations.

    Args:
        session: The SQLAlchemy async session
        table_class: The SQLAlchemy model class for the table
        record_id: The primary key (id) of the record to check
        operation: Description of the operation being performed (for error messages)

    Raises:
        TracecatRLSViolationError: If RLS blocks access to the record
    """
    if not is_rls_enabled():
        return

    if not await verify_rls_access(session, table_class, record_id):
        role = ctx_role.get()
        # Log the violation for audit purposes
        audit_rls_violation(
            table=table_class.__tablename__,
            operation=operation,
            record_id=record_id,
            role=role,
        )
        raise TracecatRLSViolationError(
            f"RLS blocked {operation} on {table_class.__tablename__}",
            table=table_class.__tablename__,
            operation=operation,
            org_id=str(role.organization_id) if role else None,
            workspace_id=str(role.workspace_id) if role and role.workspace_id else None,
        )
