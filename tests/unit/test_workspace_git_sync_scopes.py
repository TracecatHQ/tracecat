from __future__ import annotations

import uuid
from typing import Any

import pytest

from tracecat.db.models import Workspace
from tracecat.workspace_sync.enums import VcsProvider
from tracecat.workspaces.schemas import WorkspaceSettingsUpdate, WorkspaceUpdate
from tracecat.workspaces.service import _required_workspace_update_scopes


def _workspace(settings: dict[str, Any] | None = None) -> Workspace:
    return Workspace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        name="staging",
        settings=settings or {},
    )


@pytest.mark.parametrize(
    ("existing_settings", "params", "expected_scopes"),
    [
        (
            {},
            WorkspaceUpdate(name="renamed"),
            ("workspace:update",),
        ),
        (
            {},
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    git_provider=VcsProvider.GITHUB,
                    git_repo_url="git+ssh://git@github.com/org/repo.git",
                )
            ),
            ("workspace_sync:update",),
        ),
        (
            {
                "git_provider": "github",
                "git_repo_url": "git+ssh://git@github.com/org/repo.git",
            },
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    git_repo_url="git+ssh://git@github.com/org/other.git"
                )
            ),
            ("workspace_sync:update",),
        ),
        (
            {
                "git_provider": "github",
                "git_repo_url": "git+ssh://git@github.com/org/repo.git",
            },
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    git_provider=None,
                    git_repo_url=None,
                )
            ),
            ("workspace_sync:delete",),
        ),
        (
            {
                "git_provider": "github",
                "git_repo_url": "git+ssh://git@github.com/org/repo.git",
            },
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(git_provider=None),
            ),
            ("workspace_sync:delete",),
        ),
        (
            {},
            WorkspaceUpdate(
                name="renamed",
                settings=WorkspaceSettingsUpdate(
                    git_provider=VcsProvider.GITHUB,
                    git_repo_url="git+ssh://git@github.com/org/repo.git",
                ),
            ),
            ("workspace:update", "workspace_sync:update"),
        ),
        (
            {
                "git_provider": "github",
                "git_repo_url": "git+ssh://git@github.com/org/repo.git",
            },
            WorkspaceUpdate(
                name="renamed",
                settings=WorkspaceSettingsUpdate(git_repo_url=None),
            ),
            ("workspace:update", "workspace_sync:delete"),
        ),
        (
            {
                "git_provider": "github",
                "git_repo_url": "git+ssh://git@github.com/org/repo.git",
            },
            WorkspaceUpdate(settings=None),
            ("workspace:update", "workspace_sync:delete"),
        ),
        (
            {},
            WorkspaceUpdate(settings=None),
            ("workspace:update",),
        ),
        (
            {},
            WorkspaceUpdate(),
            ("workspace:update",),
        ),
    ],
)
def test_required_workspace_update_scopes(
    existing_settings: dict[str, Any],
    params: WorkspaceUpdate,
    expected_scopes: tuple[str, ...],
) -> None:
    assert (
        _required_workspace_update_scopes(_workspace(existing_settings), params)
        == expected_scopes
    )
