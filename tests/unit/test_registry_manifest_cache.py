"""DB-backed caching and force-sync tests for registry manifests."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import (
    PlatformRegistryIndex,
    PlatformRegistryRepository,
    PlatformRegistryVersion,
    RegistryRepository,
    RegistryVersion,
)
from tracecat.exceptions import RegistryError
from tracecat.executor import registry_resolver
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.versions.schemas import parse_registry_manifest_json

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
async def clear_resolver_cache() -> None:
    await registry_resolver.clear_cache()


def _make_manifest_dict(
    action_names: list[str],
    *,
    origin: str,
    module: str = "test.module",
) -> dict:
    actions: dict[str, dict] = {}
    for action_name in action_names:
        namespace, name = action_name.rsplit(".", 1)
        actions[action_name] = {
            "namespace": namespace,
            "name": name,
            "action_type": "udf",
            "description": f"Test action {action_name}",
            "interface": {"expects": {}, "returns": None},
            "implementation": {
                "type": "udf",
                "url": origin,
                "module": module,
                "name": name,
            },
        }
    return {"schema_version": "1.0", "actions": actions}


@pytest.mark.anyio
async def test_list_actions_from_index_by_repository_parses_manifest_once_and_reuses_cache(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_names = [f"acme.repo.action_{idx}" for idx in range(5)]
    repo = await session.scalar(
        select(PlatformRegistryRepository).where(
            PlatformRegistryRepository.origin == DEFAULT_REGISTRY_ORIGIN
        )
    )
    if repo is None:
        repo = PlatformRegistryRepository(origin=DEFAULT_REGISTRY_ORIGIN)
        session.add(repo)
        await session.flush()

    registry_version = PlatformRegistryVersion(
        repository_id=repo.id,
        version=f"platform-repo-once-{uuid.uuid4().hex[:8]}",
        manifest=_make_manifest_dict(action_names, origin=DEFAULT_REGISTRY_ORIGIN),
        tarball_uri="s3://platform/repo-once.tar.gz",
    )
    session.add(registry_version)
    await session.flush()
    repo.current_version_id = registry_version.id
    for action_name in action_names:
        namespace, name = action_name.rsplit(".", 1)
        session.add(
            PlatformRegistryIndex(
                registry_version_id=registry_version.id,
                namespace=namespace,
                name=name,
                action_type="udf",
                description=f"Platform action {action_name}",
                options={"include_in_schema": True},
            )
        )
    await session.commit()

    service = RegistryActionsService(session, role=svc_role)
    with patch(
        "tracecat.registry.actions.service.parse_registry_manifest_json",
        wraps=parse_registry_manifest_json,
    ) as mock_parse:
        first = await service.list_actions_from_index_by_repository(repo.id)
        second = await service.list_actions_from_index_by_repository(repo.id)

    assert {action.action for action in first} == set(action_names)
    assert {action.action for action in second} == set(action_names)
    # 5 actions in the repository across 2 calls -> manifest parsed exactly once.
    mock_parse.assert_called_once()

    # If the manifest disappears between index and manifest queries, fail
    # instead of silently dropping actions.
    with (
        patch.object(service, "_load_action_manifests", new=AsyncMock(return_value={})),
        pytest.raises(RegistryError, match="Manifest missing"),
    ):
        await service.list_actions_from_index_by_repository(repo.id)


@pytest.mark.anyio
async def test_executor_force_sync_with_same_version_string_resolves_new_implementation(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Same version string recreated with a new row ID resolves the new impl once the expired ID refreshes."""
    assert svc_role.organization_id is not None
    origin = f"git+ssh://git@github.com/acme/force-sync-{uuid.uuid4().hex[:8]}.git"
    version = "same-commit-sha"
    action_name = "acme.force.run"

    repo = RegistryRepository(organization_id=svc_role.organization_id, origin=origin)
    session.add(repo)
    await session.flush()
    v1_row = RegistryVersion(
        organization_id=svc_role.organization_id,
        repository_id=repo.id,
        version=version,
        manifest=_make_manifest_dict([action_name], origin=origin, module="acme.v1"),
        tarball_uri="s3://org/force-sync-v1.tar.gz",
    )
    session.add(v1_row)
    await session.flush()
    repo.current_version_id = v1_row.id
    await session.commit()

    lock = RegistryLock(origins={origin: version}, actions={action_name: origin})

    @asynccontextmanager
    async def _session_cm(**_kwargs: object):
        yield session

    with patch.object(
        registry_resolver,
        "get_async_session_tenant_context_manager",
        _session_cm,
    ):
        first_impl = await registry_resolver.resolve_action(
            action_name, lock, organization_id=svc_role.organization_id
        )
        assert first_impl.module == "acme.v1"

        # Simulate force-sync: delete current version row and recreate with the
        # same version string (receiving a new immutable version row ID).
        repo.current_version_id = None
        await session.flush()
        await session.execute(
            delete(RegistryVersion).where(RegistryVersion.id == v1_row.id)
        )
        v2_row = RegistryVersion(
            organization_id=svc_role.organization_id,
            repository_id=repo.id,
            version=version,
            manifest=_make_manifest_dict(
                [action_name], origin=origin, module="acme.v2"
            ),
            tarball_uri="s3://org/force-sync-v2.tar.gz",
        )
        session.add(v2_row)
        await session.flush()
        repo.current_version_id = v2_row.id
        await session.commit()

        # Expire the 60 s version-ID entry while leaving the permanent manifest
        # cache untouched. The next read still returns v1 and refreshes the ID
        # in the background; once that lands, the new row ID misses and loads v2.
        version_ids = registry_resolver._org_version_ids
        for key, cached in list(version_ids._entries.items()):
            version_ids._entries[key] = replace(cached, refresh_at=0.0)

        stale_impl = await registry_resolver.resolve_action(
            action_name, lock, organization_id=svc_role.organization_id
        )
        assert stale_impl.module == "acme.v1"
        await asyncio.gather(*version_ids._lookups.values())

        second_impl = await registry_resolver.resolve_action(
            action_name, lock, organization_id=svc_role.organization_id
        )

    assert second_impl.module == "acme.v2"
