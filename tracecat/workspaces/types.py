"""Domain types and protocols for workspace lifecycle operations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.identifiers import WorkspaceID


@dataclass(frozen=True, slots=True)
class WorkspaceDeleteRefusal:
    """One hook refusal reported during workspace-deletion preflight."""

    hook_name: str
    reason: str


class DryRunWorkspaceDeleteHook(Protocol):
    """Workspace-delete hook that also supports a read-only ``dry_run`` check."""

    async def __call__(
        self,
        session: AsyncSession,
        workspace_id: WorkspaceID,
        *,
        dry_run: bool = False,
    ) -> None: ...
