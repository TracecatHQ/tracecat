import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import (
    ManagedResource,
    ManagedTarget,
    Organization,
    Workspace,
)
from tracecat.managed_resources.enums import ManagedTargetStatus
from tracecat.managed_resources.service import ManagedResourceService
from tracecat.workspace_sync.enums import SyncResourceType

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for these tests."""
    yield


def _managed_resource(
    workspace_id: uuid.UUID,
    local_id: uuid.UUID,
    resource_type: SyncResourceType = SyncResourceType.WORKFLOW,
    source_id: str | None = None,
) -> ManagedResource:
    return ManagedResource(
        workspace_id=workspace_id,
        resource_type=resource_type,
        local_id=local_id,
        source_id=source_id or f"source-{local_id.hex[:8]}",
        source_path=f"workflows/{local_id.hex[:8]}.yml",
        deployed_tag="v1.0.0",
        deployed_commit_sha="a" * 40,
    )


@pytest.fixture
async def service(session: AsyncSession, svc_role: Role) -> ManagedResourceService:
    return ManagedResourceService(session=session, role=svc_role)


async def test_get_managed_resource_ignores_other_workspaces(
    session: AsyncSession,
    svc_organization: Organization,
    service: ManagedResourceService,
) -> None:
    other_workspace = Workspace(
        name="other-workspace", organization_id=svc_organization.id
    )
    session.add(other_workspace)
    await session.flush()
    local_id = uuid.uuid4()
    session.add(_managed_resource(other_workspace.id, local_id))
    await session.flush()

    assert (
        await service.get_managed_resource(SyncResourceType.WORKFLOW, local_id) is None
    )


async def test_get_managed_resources_empty_input(
    service: ManagedResourceService,
) -> None:
    assert await service.get_managed_resources(SyncResourceType.WORKFLOW, []) == {}


async def test_duplicate_source_id_in_workspace_is_rejected(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    session.add(_managed_resource(svc_workspace.id, uuid.uuid4(), source_id="dup"))
    await session.flush()

    # The savepoint keeps the session usable for fixture cleanup.
    with pytest.raises(IntegrityError, match="uq_managed_resource_source"):
        async with session.begin_nested():
            session.add(
                _managed_resource(svc_workspace.id, uuid.uuid4(), source_id="dup")
            )


async def test_second_target_for_workspace_is_rejected(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    target = ManagedTarget(workspace_id=svc_workspace.id, pinned_tag="v1.0.0")
    session.add(target)
    await session.flush()
    await session.refresh(target)
    assert target.last_rollout_status is ManagedTargetStatus.PENDING

    with pytest.raises(IntegrityError, match="uq_managed_target_workspace_id"):
        async with session.begin_nested():
            session.add(
                ManagedTarget(workspace_id=svc_workspace.id, pinned_tag="v2.0.0")
            )
