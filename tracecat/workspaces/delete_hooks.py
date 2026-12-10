"""Discover and run installed hooks inside the workspace-deletion transaction.

Installed packages can register async hooks under the
``tracecat.workspace_delete_hooks`` entry-point group::

    [project.entry-points."tracecat.workspace_delete_hooks"]
    my_extension = "my_package.hooks:on_workspace_delete"

Each entry point must resolve to an async callable with signature
``async def hook(session: AsyncSession, workspace_id: WorkspaceID) -> None``.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Mapping
from functools import lru_cache
from importlib.metadata import entry_points
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.identifiers import WorkspaceID

WORKSPACE_DELETE_HOOK_ENTRY_POINT_GROUP = "tracecat.workspace_delete_hooks"
_HOOK_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,49}")


@runtime_checkable
class WorkspaceDeleteHook(Protocol):
    """An async hook invoked inside a workspace-deletion transaction.

    Hooks run before the workspace row is deleted and before the transaction
    commits, sharing the caller's ``AsyncSession`` so extension writes (such as
    tombstones) commit or roll back atomically with the workspace deletion.

    Hooks must not commit or roll back ``session`` directly; the caller owns
    the transaction boundary. Raising any exception aborts the workspace delete
    and rolls back the transaction.
    """

    async def __call__(
        self, session: AsyncSession, workspace_id: WorkspaceID
    ) -> None: ...


def _is_async_callable(obj: object) -> bool:
    """Return whether ``obj`` is an async function or async callable instance."""
    if isinstance(obj, type) or not callable(obj):
        return False
    return inspect.iscoroutinefunction(obj) or inspect.iscoroutinefunction(
        type(obj).__call__
    )


@lru_cache(maxsize=1)
def load_workspace_delete_hooks() -> Mapping[str, WorkspaceDeleteHook]:
    """Load installed workspace-delete hooks once, sorted by entry-point name.

    Invalid, duplicate, or non-async entry points raise immediately so a
    misconfigured hook fails closed instead of silently skipping cleanup.

    Returns:
        Read-only mapping of entry-point name to validated hook callable.
    """
    hooks: dict[str, WorkspaceDeleteHook] = {}
    installed = sorted(
        entry_points(group=WORKSPACE_DELETE_HOOK_ENTRY_POINT_GROUP),
        key=lambda ep: ep.name,
    )
    for entry in installed:
        if not _HOOK_NAME_RE.fullmatch(entry.name):
            raise ValueError(f"Invalid workspace delete hook identifier: {entry.name}")
        if entry.name in hooks:
            raise ValueError(f"Duplicate workspace delete hook: {entry.name}")
        hook = entry.load()
        if not _is_async_callable(hook):
            raise TypeError(
                f"Workspace delete hook {entry.name} must be an async callable"
            )
        try:
            inspect.signature(hook).bind(None, None)
        except (TypeError, ValueError) as exc:
            raise TypeError(
                f"Workspace delete hook {entry.name} must accept (session, workspace_id)"
            ) from exc
        hooks[entry.name] = hook
    return MappingProxyType(hooks)


async def run_workspace_delete_hooks(
    session: AsyncSession, workspace_id: WorkspaceID
) -> None:
    """Run all installed workspace-delete hooks inside the active transaction.

    Hooks execute in deterministic sorted order by entry-point name using the
    caller's ``session`` before the workspace row is deleted. Any exception
    raised by a hook (or by hook discovery) propagates to the caller, aborting
    the workspace deletion and rolling back the transaction. When no hooks are
    installed, this returns immediately without touching ``session``.

    Args:
        session: Active database session for the workspace-deletion transaction.
        workspace_id: ID of the workspace being deleted.
    """
    hooks = load_workspace_delete_hooks()
    if not hooks:
        return
    for name, hook in hooks.items():
        transaction_before = (
            session.get_transaction() if session.in_transaction() else None
        )
        await hook(session, workspace_id)
        if (
            transaction_before is not None
            and session.get_transaction() is not transaction_before
        ):
            raise RuntimeError(
                f"Workspace delete hook {name} must not commit or roll back the session"
            )
