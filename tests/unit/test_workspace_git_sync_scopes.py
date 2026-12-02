from __future__ import annotations

import uuid
from typing import Any

import pytest

from tracecat.auth.types import Role
from tracecat.db.models import Workspace
from tracecat.workspace_sync.enums import VcsProvider
from tracecat.workspaces.router import _workspace_read_for_role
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
                "git_provider": "gitlab",
                "git_repo_url": "git+ssh://git@gitlab.example.com/org/repo.git",
            },
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(git_provider=None),
            ),
            ("workspace_sync:update",),
        ),
        (
            {
                "git_provider": "gitlab",
            },
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(git_provider=None),
            ),
            ("workspace_sync:delete",),
        ),
        (
            {
                "git_provider": "github",
                "git_repo_url": "git+ssh://git@github.com/org/repo.git",
            },
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    git_provider=VcsProvider.GITLAB,
                    git_repo_url=None,
                ),
            ),
            ("workspace_sync:delete", "workspace_sync:update"),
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


def test_workspace_read_for_role_redacts_non_git_settings_without_workspace_read() -> (
    None
):
    ws = _workspace(
        {
            "git_provider": "gitlab",
            "git_repo_url": "git+ssh://git@gitlab.example.com/org/repo.git",
            "workflow_default_timeout_seconds": 300,
            "allowed_attachment_extensions": [".pdf"],
        }
    )
    ws.default_agent_preset_id = uuid.uuid4()

    git_only_role = Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        organization_id=ws.organization_id,
        workspace_id=ws.id,
        scopes=frozenset({"workspace_sync:read"}),
    )
    redacted = _workspace_read_for_role(
        ws,
        git_only_role,
        unsafe_disable_secret_error_withholding_allowed=True,
    )
    assert redacted.settings is not None
    assert redacted.settings.git_provider == VcsProvider.GITLAB
    assert (
        redacted.settings.git_repo_url
        == "git+ssh://git@gitlab.example.com/org/repo.git"
    )
    assert redacted.settings.workflow_default_timeout_seconds is None
    assert redacted.settings.allowed_attachment_extensions is None
    assert redacted.default_agent_preset_id is None
    assert redacted.unsafe_disable_secret_error_withholding_allowed is False

    full_role = Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        organization_id=ws.organization_id,
        workspace_id=ws.id,
        scopes=frozenset({"workspace:read"}),
    )
    full = _workspace_read_for_role(
        ws,
        full_role,
        unsafe_disable_secret_error_withholding_allowed=True,
    )
    assert full.settings is not None
    assert full.settings.workflow_default_timeout_seconds == 300
    assert full.settings.allowed_attachment_extensions == [".pdf"]
    assert full.default_agent_preset_id == ws.default_agent_preset_id
    assert full.unsafe_disable_secret_error_withholding_allowed is True
