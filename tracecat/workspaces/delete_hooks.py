"""Discover and run installed hooks inside the workspace-deletion transaction.

Installed packages can register async hooks under the
``tracecat.workspace_delete_hooks`` entry-point group::

    [project.entry-points."tracecat.workspace_delete_hooks"]
    my_extension = "my_package.hooks:on_workspace_delete"

Each entry point must resolve to an async callable with signature
``async def hook(session: AsyncSession, workspace_id: WorkspaceID) -> None``.
Hooks may optionally accept a ``dry_run: bool = False`` keyword argument; when
called with ``dry_run=True`` (for example, during multi-workspace organization
deletion preflight), the hook checks whether the workspace can be deleted
without mutating external state and raises a user-facing refusal error if not.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import entry_points
from types import MappingProxyType
from typing import Protocol, TypeGuard, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction

from tracecat.exceptions import (
    TracecatConflictError,
    TracecatManagementError,
    TracecatValidationError,
)
from tracecat.identifiers import WorkspaceID

WORKSPACE_DELETE_HOOK_ENTRY_POINT_GROUP = "tracecat.workspace_delete_hooks"
_HOOK_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,49}")
_REFUSAL_EXCEPTIONS = (
    TracecatValidationError,
    TracecatManagementError,
    TracecatConflictError,
)


@dataclass(frozen=True, slots=True)
class WorkspaceDeleteRefusal:
    """One hook refusal reported during workspace-deletion preflight."""

    hook_name: str
    reason: str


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


class _DryRunWorkspaceDeleteHook(WorkspaceDeleteHook, Protocol):
    """Workspace-delete hook that also supports a read-only ``dry_run`` check."""

    async def __call__(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        *,
        dry_run: bool = False,
    ) -> None: ...


def _is_async_callable(obj: object) -> bool:
    """Return whether ``obj`` is an async function or async callable instance."""
    if isinstance(obj, type) or not callable(obj):
        return False
    return inspect.iscoroutinefunction(obj) or inspect.iscoroutinefunction(
        type(obj).__call__
    )


def _supports_dry_run(
    hook: WorkspaceDeleteHook,
) -> TypeGuard[_DryRunWorkspaceDeleteHook]:
    """Return whether ``hook`` explicitly declares a ``dry_run`` keyword parameter."""
    param = inspect.signature(hook).parameters.get("dry_run")
    return param is not None and param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _ensure_same_transaction(
    session: AsyncSession,
    transaction_before: AsyncSessionTransaction | None,
    hook_name: str,
) -> None:
    if (
        transaction_before is not None
        and session.get_transaction() is not transaction_before
    ):
        raise RuntimeError(
            f"Workspace delete hook {hook_name} must not commit or roll back the session"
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


async def check_workspace_delete_hooks(
    session: AsyncSession, workspace_id: WorkspaceID
) -> list[WorkspaceDeleteRefusal]:
    """Run read-only preflight checks for hooks that support ``dry_run``.

    Hooks that do not declare a ``dry_run`` parameter are skipped during
    preflight and still run in ``run_workspace_delete_hooks``. User-facing
    refusal errors are collected as ``WorkspaceDeleteRefusal`` entries so
    multi-workspace deletes can log hook names and report blocked workspaces
    before mutating anything; unexpected errors and session transaction
    violations propagate immediately.

    Args:
        session: Active database session for the deletion transaction.
        workspace_id: ID of the workspace being checked.

    Returns:
        Refusals reported by hooks for this workspace.
    """
    hooks = load_workspace_delete_hooks()
    if not hooks:
        return []
    refusals: list[WorkspaceDeleteRefusal] = []
    for name, hook in hooks.items():
        if not _supports_dry_run(hook):
            continue
        transaction_before = (
            session.get_transaction() if session.in_transaction() else None
        )
        try:
            await hook(session, workspace_id, dry_run=True)
        except _REFUSAL_EXCEPTIONS as exc:
            _ensure_same_transaction(session, transaction_before, name)
            refusals.append(
                WorkspaceDeleteRefusal(
                    hook_name=name,
                    reason=str(exc).strip() or type(exc).__name__,
                )
            )
        else:
            _ensure_same_transaction(session, transaction_before, name)
    return refusals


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
        _ensure_same_transaction(session, transaction_before, name)
