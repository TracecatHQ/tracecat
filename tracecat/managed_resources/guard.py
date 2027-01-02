"""The managed write guard: refuse changes to resources the content pack owns.

A managed resource is locked for every role in the organization, admins
included. Each resource service calls :func:`ensure_unmanaged` before
it updates or deletes, so the API, the SDK and internal callers all hit the
same check. The content pack installer is the only writer allowed
through, and it says so explicitly with :func:`managed_write_bypass`, never
with a role flag.

Example: an org owner PATCHes a managed workflow's title. The service calls
``ensure_unmanaged(session, workspace_id, SyncResourceType.WORKFLOW, id)``,
which finds a ``managed_resource`` row and raises
:class:`ManagedResourceLockedError`; the API answers 403 with
"Managed by Tracecat. Detach to edit."
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import ManagedResource
from tracecat.exceptions import TracecatAuthorizationError
from tracecat.workspace_sync.enums import SyncResourceType

LOCKED_MESSAGE = "Managed by Tracecat. Detach to edit."
RESPONSE_ACTION_LOCKED_MESSAGE = (
    "Built-in response actions can't be detached. Duplicate the workflow it runs "
    "and create your own response action for it."
)

_bypass: ContextVar[bool] = ContextVar("managed_write_bypass", default=False)


class ManagedResourceLockedError(TracecatAuthorizationError):
    """A caller tried to change a managed resource."""

    def __init__(
        self, resource_type: SyncResourceType | str, local_id: uuid.UUID
    ) -> None:
        resource_type_value = (
            resource_type.value
            if isinstance(resource_type, SyncResourceType)
            else resource_type
        )
        message = (
            RESPONSE_ACTION_LOCKED_MESSAGE
            if resource_type_value == SyncResourceType.RESPONSE_ACTION.value
            else LOCKED_MESSAGE
        )
        super().__init__(
            message,
            detail={"resource_type": resource_type_value, "local_id": str(local_id)},
        )
        self.resource_type = resource_type_value
        self.local_id = local_id


@contextmanager
def managed_write_bypass() -> Iterator[None]:
    """Let the content pack installer write managed resources.

    Only that internal path may enter this context. It is a context
    variable, so it covers exactly the code awaited inside the block.
    """
    token = _bypass.set(True)
    try:
        yield
    finally:
        _bypass.reset(token)


def bypass_active() -> bool:
    """Return whether a managed-write bypass covers the current code."""
    return _bypass.get()


def ownership_lock_key(workspace_id: uuid.UUID) -> int:
    """Advisory lock key that serializes ownership changes in one workspace."""
    digest = hashlib.sha256(f"managed-resources:{workspace_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def hold_ownership_lock(
    session: AsyncSession, workspace_id: uuid.UUID, *, shared: bool
) -> None:
    """Hold the workspace's ownership lock until the transaction ends.

    Guard checks take it shared, so a check and the write after it finish
    before a content pack install can record new ownership. An install takes it
    exclusive while it imports and records managed rows, so no customer write can pass
    the check and land after the install claims the resource.
    """
    function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await session.execute(
        text(f"SELECT {function}(:key)"), {"key": ownership_lock_key(workspace_id)}
    )


async def hold_for_customer_write(
    session: AsyncSession, workspace_id: uuid.UUID | None
) -> None:
    """Take the shared ownership lock for a customer write with no guard check.

    Creating a resource checks no ownership, but a content pack install refuses
    names that are already taken. Holding the lock keeps a create from landing
    between that check and the import. Skipped inside an install, which
    holds the lock exclusively.
    """
    if workspace_id is None or bypass_active():
        return
    await hold_ownership_lock(session, workspace_id, shared=True)


async def refresh_for_customer_write(
    session: AsyncSession, workspace_id: uuid.UUID | None, obj: object
) -> None:
    """Take the shared ownership lock, then re-read ``obj``.

    An update compares the request with the resource's current state. The
    caller may have loaded it before an upgrade changed it, so read it
    again once no upgrade can be writing.
    """
    if workspace_id is None or bypass_active():
        return
    await hold_ownership_lock(session, workspace_id, shared=True)
    await session.refresh(obj)


async def is_managed(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    resource_type: SyncResourceType,
    local_id: uuid.UUID,
) -> bool:
    """Return whether one resource is managed, in one indexed query.

    Takes the workspace's ownership lock shared first; see
    :func:`hold_ownership_lock`.
    """
    await hold_ownership_lock(session, workspace_id, shared=True)
    return bool(
        await session.scalar(
            select(
                exists().where(
                    ManagedResource.workspace_id == workspace_id,
                    ManagedResource.resource_type == resource_type.value,
                    ManagedResource.local_id == local_id,
                )
            )
        )
    )


async def managed_local_ids(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    resource_type: SyncResourceType,
    local_ids: Collection[uuid.UUID] | None = None,
) -> set[uuid.UUID]:
    """Return which of ``local_ids`` are managed, or every managed id if ``None``."""
    await hold_ownership_lock(session, workspace_id, shared=True)
    stmt = select(ManagedResource.local_id).where(
        ManagedResource.workspace_id == workspace_id,
        ManagedResource.resource_type == resource_type.value,
    )
    if local_ids is not None:
        if not local_ids:
            return set()
        stmt = stmt.where(ManagedResource.local_id.in_(local_ids))
    return set(await session.scalars(stmt))


async def ensure_unmanaged(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID | None,
    resource_type: SyncResourceType,
    local_id: uuid.UUID,
) -> None:
    """Refuse a change to a managed resource unless a bypass is active.

    Raises:
        ManagedResourceLockedError: The resource is managed.
    """
    if workspace_id is None or bypass_active():
        return
    if await is_managed(
        session,
        workspace_id=workspace_id,
        resource_type=resource_type,
        local_id=local_id,
    ):
        raise ManagedResourceLockedError(resource_type, local_id)


async def ensure_none_managed(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID | None,
    resource_type: SyncResourceType,
    local_ids: Collection[uuid.UUID],
) -> None:
    """Refuse a batch change if any resource in it is managed.

    Raises:
        ManagedResourceLockedError: For the first managed resource found.
    """
    if workspace_id is None or bypass_active() or not local_ids:
        return
    managed = await managed_local_ids(
        session,
        workspace_id=workspace_id,
        resource_type=resource_type,
        local_ids=local_ids,
    )
    if managed:
        raise ManagedResourceLockedError(resource_type, min(managed))
