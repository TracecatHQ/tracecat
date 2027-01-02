"""PostgreSQL advisory lock helpers for distributed coordination."""

import hashlib
import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.orm import Session

from tracecat.db.exceptions import AdvisoryLockLostError
from tracecat.identifiers import WorkspaceID

_HOLDS_LOCK = text(
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'"
    " AND granted AND pid = pg_backend_pid() AND objsubid = 1"
    " AND classid::bigint = :high AND objid::bigint = :low)"
)


@asynccontextmanager
async def hold_pg_advisory_xact_lock(
    engine: AsyncEngine, key: int, *, wait: bool = True
) -> AsyncIterator[AsyncConnection | None]:
    """Hold a transaction-scoped lock on a dedicated connection.

    The lock's transaction stays open until the context exits, so work that
    commits several times on other connections stays serialized. The lock
    never outlives that transaction, which keeps it correct behind a
    transaction-mode connection pooler. Finish the protected work inside the
    context so a waiter starts only after that work has committed, and guard
    its sessions with ``require_lock_holder_on_commit``.

    Args:
        engine: Engine to check the lock connection out of
        key: 64-bit integer key for the lock
        wait: Block until the lock is free instead of trying once

    Yields:
        The holder connection, or None if ``wait`` is unset and the lock is held

    Raises:
        ValueError: If key is out of valid range for PostgreSQL advisory locks
    """
    if not (-(2**63) <= key < 2**63):
        raise ValueError(f"Lock key {key} out of range for PostgreSQL advisory locks")
    # Closing the connection rolls back its transaction, releasing the lock.
    lock_fn = "pg_advisory_xact_lock" if wait else "pg_try_advisory_xact_lock"
    async with engine.connect() as connection:
        # The transaction idles while other connections do the work. A server
        # idle timeout would end it and release the lock mid-work.
        await connection.execute(
            text("SET LOCAL idle_in_transaction_session_timeout = 0")
        )
        result = await connection.execute(text(f"SELECT {lock_fn}(:key)"), {"key": key})
        yield connection if wait or result.scalar() is True else None


def require_lock_holder_on_commit(
    session: AsyncSession, holder: AsyncConnection, key: int
) -> None:
    """Fail each commit of ``session`` unless ``holder`` still holds the lock.

    If the holder's transaction ends, PostgreSQL releases its lock while this
    session's connection stays usable. Checking the holder first keeps a
    commit from landing after another process has taken the lock.
    """

    if not (-(2**63) <= key < 2**63):
        raise ValueError(f"Lock key {key} out of range for PostgreSQL advisory locks")
    if (holder_connection := holder.sync_connection) is None:
        raise RuntimeError("Lock holder connection is not open")
    # pg_locks splits a bigint advisory key into two 32-bit halves.
    key_parts = {"high": (key >> 32) & 0xFFFFFFFF, "low": key & 0xFFFFFFFF}

    def check_holder(sync_session: Session) -> None:
        # Commit flushes after this hook; flush first so no write waits after
        # the check.
        sync_session.flush()
        try:
            held = holder_connection.execute(_HOLDS_LOCK, key_parts).scalar()
        except Exception as exc:
            # The holder is unusable. Invalidate it so releasing it doesn't try
            # a rollback on a dead socket and replace this error with that one.
            holder_connection.invalidate(exc)
            raise AdvisoryLockLostError("Advisory lock holder ended") from exc
        if held is not True:
            raise AdvisoryLockLostError("Advisory lock is no longer held")

    event.listen(session.sync_session, "before_commit", check_holder)


async def try_pg_advisory_xact_lock(session: AsyncSession, key: int) -> bool:
    """Try to acquire a transaction-scoped PostgreSQL advisory lock."""
    if not (-(2**63) <= key < 2**63):
        raise ValueError(f"Lock key {key} out of range for PostgreSQL advisory locks")

    result = await session.execute(
        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}
    )
    return result.scalar() is True


async def pg_advisory_xact_lock(session: AsyncSession, key: int) -> None:
    """Acquire a transaction-scoped lock; use before reading at READ COMMITTED.

    Repeatable snapshots that may wait need ``hold_pg_advisory_xact_lock``
    before the snapshot transaction starts instead.
    """
    if not (-(2**63) <= key < 2**63):
        raise ValueError(f"Lock key {key} out of range for PostgreSQL advisory locks")
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


async def pg_advisory_xact_lock_shared(session: AsyncSession, key: int) -> None:
    """Acquire a transaction-scoped lock in shared mode.

    Shared holders don't block each other; they wait for, and block, a
    holder of the same key taken with ``pg_advisory_xact_lock``.
    """
    if not (-(2**63) <= key < 2**63):
        raise ValueError(f"Lock key {key} out of range for PostgreSQL advisory locks")
    await session.execute(
        text("SELECT pg_advisory_xact_lock_shared(:key)"), {"key": key}
    )


async def lock_mcp_refresh_token_users(
    session: AsyncSession, user_ids: Iterable[uuid.UUID]
) -> None:
    """Take the transaction-scoped MCP refresh-token lock of each user.

    Rotation holds a user's lock until it commits, and the membership-delete
    trigger takes it before revoking, so a removal sees a rotation's
    replacement token. A transaction that also locks other users' token rows
    and then removes memberships must take these locks first, or it can
    deadlock with a rotation. Users are locked in a stable order. The key must
    match ``revoke_mcp_tokens_on_membership_delete()``.
    """
    for user_id in sorted(set(user_ids)):
        await session.execute(
            text(
                "SELECT pg_advisory_xact_lock(hashtextextended("
                "'mcp_refresh_token:' || CAST(:user_id AS uuid)::text, 0))"
            ),
            {"user_id": user_id},
        )


async def lock_trigger_config(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Serialize a workspace's trigger config writes until the transaction ends.

    ``TriggersService`` takes it before every write that checks or changes a
    trigger's targets or managed event source cap; workspace/organization
    deletion and schedule action switches take it too.
    """
    await pg_advisory_xact_lock(
        session,
        derive_lock_key_from_parts("tracecat.triggers.config", str(workspace_id)),
    )


async def lock_audit_webhook_settings(
    session: AsyncSession, organization_id: uuid.UUID | None
) -> None:
    """Serialize audit webhook URL and header writes until the transaction ends."""
    scope = str(organization_id) if organization_id is not None else "platform"
    await pg_advisory_xact_lock(
        session,
        derive_lock_key_from_parts("tracecat.audit_webhook", scope),
    )


def derive_lock_key(workspace_id: WorkspaceID, repo_url: str) -> int:
    """Derive a stable 64-bit lock key from workspace_id and repo_url.

    Args:
        workspace_id: UUID string of the workspace
        repo_url: Git repository URL

    Returns:
        64-bit signed integer key suitable for PostgreSQL advisory locks

    Raises:
        ValueError: If inputs are invalid (empty, None, or too long)
    """
    ws_id = str(workspace_id)
    if not isinstance(ws_id, str) or not isinstance(repo_url, str):
        raise ValueError("workspace_id and repo_url must be strings")
    if not ws_id or not repo_url:
        raise ValueError("workspace_id and repo_url must be non-empty")
    if len(ws_id) > 100 or len(repo_url) > 500:
        raise ValueError(
            "Input strings too long (workspace_id max 100, repo_url max 500 chars)"
        )

    combined = f"{ws_id}:{repo_url}"
    digest = hashlib.sha256(combined.encode("utf-8")).digest()
    # Take first 8 bytes and convert to signed 64-bit int
    raw_int = int.from_bytes(digest[:8], "big")
    # Ensure it fits in signed 64-bit range
    return raw_int % (2**63)


def derive_lock_key_from_parts(*parts: str) -> int:
    """Derive a stable 64-bit lock key from arbitrary string parts.

    This is useful for distributed coordination where you want a stable key
    without having a workspace_id/repo_url pair.
    """
    if not parts:
        raise ValueError("parts must be non-empty")

    if any(not isinstance(part, str) for part in parts):
        raise ValueError("parts must all be strings")

    if any(not part for part in parts):
        raise ValueError("parts must all be non-empty")

    # Guard against accidentally hashing huge strings (e.g. full payloads)
    if any(len(part) > 500 for part in parts):
        raise ValueError("part strings too long (max 500 chars each)")

    combined = ":".join(parts)
    digest = hashlib.sha256(combined.encode("utf-8")).digest()
    raw_int = int.from_bytes(digest[:8], "big")
    return raw_int % (2**63)
