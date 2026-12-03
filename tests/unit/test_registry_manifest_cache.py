"""DB-backed caching, force-sync, and multi-tenant isolation tests for registry manifests."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.auth.types import Role
from tracecat.db.models import (
    Organization,
    PlatformRegistryIndex,
    PlatformRegistryRepository,
    PlatformRegistryVersion,
    RegistryIndex,
    RegistryRepository,
    RegistryVersion,
)
from tracecat.executor import registry_resolver
from tracecat.registry.actions.service import RegistryActionsService, _parse_manifest
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.versions.schemas import (
    RegistryVersionManifest,
    registry_manifest_fingerprint,
)
from tracecat.tiers.enums import Entitlement
from tracecat.tiers.schemas import EffectiveEntitlements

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


async def _seed_platform_registry(
    session: AsyncSession,
    *,
    origin: str,
    version: str,
    action_names: list[str],
    module: str = "test.module",
) -> PlatformRegistryRepository:
    repo = await session.scalar(
        select(PlatformRegistryRepository).where(
            PlatformRegistryRepository.origin == origin
        )
    )
    if repo is None:
        repo = PlatformRegistryRepository(origin=origin)
        session.add(repo)
        await session.flush()

    registry_version = PlatformRegistryVersion(
        repository_id=repo.id,
        version=version,
        manifest=_make_manifest_dict(action_names, origin=origin, module=module),
        tarball_uri=f"s3://platform/{version}.tar.gz",
    )
    session.add(registry_version)
    await session.flush()

    repo.current_version_id = registry_version.id
    session.add(repo)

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
    return repo


async def _seed_org_registry(
    session: AsyncSession,
    *,
    role: Role,
    origin: str,
    version: str,
    action_names: list[str],
    module: str = "test.module",
) -> RegistryRepository:
    repo = RegistryRepository(
        organization_id=role.organization_id,
        origin=origin,
    )
    session.add(repo)
    await session.flush()

    registry_version = RegistryVersion(
        organization_id=role.organization_id,
        repository_id=repo.id,
        version=version,
        manifest=_make_manifest_dict(action_names, origin=origin, module=module),
        tarball_uri=f"s3://org/{version}.tar.gz",
    )
    session.add(registry_version)
    await session.flush()

    repo.current_version_id = registry_version.id
    session.add(repo)

    for action_name in action_names:
        namespace, name = action_name.rsplit(".", 1)
        session.add(
            RegistryIndex(
                organization_id=role.organization_id,
                registry_version_id=registry_version.id,
                namespace=namespace,
                name=name,
                action_type="udf",
                description=f"Org action {action_name}",
                options={"include_in_schema": True},
            )
        )
    await session.commit()
    return repo


@pytest.mark.anyio
async def test_list_actions_from_index_by_repository_parses_manifest_once_and_reuses_cache(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_names = [f"acme.repo.action_{idx}" for idx in range(5)]
    repo = await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-repo-once-1.0",
        action_names=action_names,
    )

    service = RegistryActionsService(session, role=svc_role)
    with patch(
        "tracecat.registry.actions.service._parse_manifest",
        wraps=_parse_manifest,
    ) as mock_parse:
        first = await service.list_actions_from_index_by_repository(repo.id)
        second = await service.list_actions_from_index_by_repository(repo.id)

    assert {action.action for action in first} == set(action_names)
    assert {action.action for action in second} == set(action_names)
    # 5 actions in the repository across 2 calls -> manifest parsed exactly once.
    mock_parse.assert_called_once()


@pytest.mark.anyio
async def test_executor_force_sync_with_same_version_string_resolves_new_implementation(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Resolve, force-sync same version string with different content, resolve again -> new impl."""
    assert svc_role.organization_id is not None
    origin = f"git+ssh://git@github.com/acme/force-sync-{uuid.uuid4().hex[:8]}.git"
    version = "same-commit-sha"
    action_name = "acme.force.run"

    repo = await _seed_org_registry(
        session,
        role=svc_role,
        origin=origin,
        version=version,
        action_names=[action_name],
        module="acme.force.v1",
    )
    old_version_id = repo.current_version_id
    assert old_version_id is not None

    manifest_v1 = RegistryVersionManifest.model_validate(
        _make_manifest_dict([action_name], origin=origin, module="acme.force.v1")
    )
    manifest_v2_dict = _make_manifest_dict(
        [action_name], origin=origin, module="acme.force.v2"
    )
    manifest_v2 = RegistryVersionManifest.model_validate(manifest_v2_dict)

    lock_v1 = RegistryLock(
        origins={origin: version},
        actions={action_name: origin},
        origin_fingerprints={origin: registry_manifest_fingerprint(manifest_v1)},
    )
    lock_v2 = RegistryLock(
        origins={origin: version},
        actions={action_name: origin},
        origin_fingerprints={origin: registry_manifest_fingerprint(manifest_v2)},
    )

    @asynccontextmanager
    async def _session_cm(**_kwargs: object):
        yield session

    with patch.object(
        registry_resolver,
        "get_async_session_tenant_context_manager",
        _session_cm,
    ):
        first_impl = await registry_resolver.resolve_action(
            action_name, lock_v1, organization_id=svc_role.organization_id
        )
        assert first_impl.module == "acme.force.v1"

        # Simulate force-sync: delete current version and recreate with same version string.
        repo.current_version_id = None
        await session.flush()
        await session.execute(
            delete(RegistryVersion).where(RegistryVersion.id == old_version_id)
        )
        replacement = RegistryVersion(
            organization_id=svc_role.organization_id,
            repository_id=repo.id,
            version=version,
            manifest=manifest_v2_dict,
            tarball_uri="s3://org/force-sync-v2.tar.gz",
        )
        session.add(replacement)
        await session.flush()
        repo.current_version_id = replacement.id
        await session.commit()

        second_impl = await registry_resolver.resolve_action(
            action_name, lock_v2, organization_id=svc_role.organization_id
        )

    assert second_impl.module == "acme.force.v2"


@pytest.mark.anyio
async def test_concurrent_orgs_with_distinct_custom_registries_and_entitlements_have_zero_leakage(
    svc_role: Role,
) -> None:
    """Gate B1 negative test: concurrent orgs with same origin+version never leak across tenants."""
    assert svc_role.organization_id is not None
    org_a_id = svc_role.organization_id
    org_b_id = uuid.uuid4()
    role_a = svc_role
    role_b = svc_role.model_copy(update={"organization_id": org_b_id})

    platform_action = "acme.iso.platform"
    gated_action = "acme.iso.case_addon"
    org_a_action = "acme.iso.tenant_a_secret"
    org_b_action = "acme.iso.tenant_b_secret"
    shared_custom_origin = (
        f"git+ssh://git@github.com/shared-name/custom-{uuid.uuid4().hex[:8]}.git"
    )
    platform_version = f"platform-iso-{uuid.uuid4().hex[:8]}"

    engine = create_async_engine(
        TEST_DB_CONFIG.test_url,
        isolation_level="READ COMMITTED",
        poolclass=NullPool,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    prev_platform_version_id: uuid.UUID | None = None
    created_platform_version_id: uuid.UUID | None = None
    repo_a_id: uuid.UUID | None = None
    repo_b_id: uuid.UUID | None = None

    try:
        async with session_factory() as seed_session:
            seed_session.add(
                Organization(
                    id=org_b_id,
                    name="Tenant B",
                    slug=f"tenant-b-{uuid.uuid4().hex[:8]}",
                )
            )
            await seed_session.flush()

            existing_platform_repo = await seed_session.scalar(
                select(PlatformRegistryRepository).where(
                    PlatformRegistryRepository.origin == DEFAULT_REGISTRY_ORIGIN
                )
            )
            if existing_platform_repo is not None:
                prev_platform_version_id = existing_platform_repo.current_version_id

            platform_repo = await _seed_platform_registry(
                seed_session,
                origin=DEFAULT_REGISTRY_ORIGIN,
                version=platform_version,
                action_names=[platform_action],
            )
            created_platform_version_id = platform_repo.current_version_id
            assert created_platform_version_id is not None
            seed_session.add(
                PlatformRegistryIndex(
                    registry_version_id=created_platform_version_id,
                    namespace="acme.iso",
                    name="case_addon",
                    action_type="udf",
                    description="Case addon action",
                    options={
                        "include_in_schema": True,
                        "required_entitlements": ["case_addons"],
                    },
                )
            )
            await seed_session.commit()

            # Deliberately reuse the same custom origin and version string across Org A and Org B.
            repo_a = await _seed_org_registry(
                seed_session,
                role=role_a,
                origin=shared_custom_origin,
                version="v1",
                action_names=[org_a_action],
                module="tenant_a.module",
            )
            repo_b = await _seed_org_registry(
                seed_session,
                role=role_b,
                origin=shared_custom_origin,
                version="v1",
                action_names=[org_b_action],
                module="tenant_b.module",
            )
            repo_a_id = repo_a.id
            repo_b_id = repo_b.id

        entitlements_by_org = {
            org_a_id: EffectiveEntitlements(custom_registry=True, case_addons=True),
            org_b_id: EffectiveEntitlements(custom_registry=True, case_addons=False),
        }

        async def fake_effective_entitlements(
            _self: object, org_id: uuid.UUID
        ) -> EffectiveEntitlements:
            return entitlements_by_org[org_id]

        async def fake_is_org_entitled(
            _session: object, org_id: uuid.UUID, entitlement: Entitlement
        ) -> bool:
            return bool(getattr(entitlements_by_org[org_id], entitlement.value, False))

        @asynccontextmanager
        async def _tenant_cm(**_kwargs: object):
            async with session_factory() as s:
                yield s

        lock_a = RegistryLock(
            origins={shared_custom_origin: "v1"},
            actions={org_a_action: shared_custom_origin},
            origin_fingerprints={shared_custom_origin: "fp-org-a"},
        )
        lock_b = RegistryLock(
            origins={shared_custom_origin: "v1"},
            actions={org_b_action: shared_custom_origin},
            origin_fingerprints={shared_custom_origin: "fp-org-b"},
        )

        async def fetch_org_views(
            role: Role,
            repo_id: uuid.UUID,
            action_name: str,
            lock: RegistryLock,
        ) -> tuple[set[str], set[str], str | None]:
            assert role.organization_id is not None
            async with session_factory() as org_session:
                svc = RegistryActionsService(org_session, role=role)
                index_entries = await svc.list_actions_from_index(include_locked=False)
                repo_actions = await svc.list_actions_from_index_by_repository(repo_id)
            resolved = await registry_resolver.resolve_action(
                action_name, lock, organization_id=role.organization_id
            )
            list_names = {
                f"{entry.namespace}.{entry.name}" for entry, _origin in index_entries
            }
            repo_names = {item.action for item in repo_actions}
            return list_names, repo_names, resolved.module

        with (
            patch(
                "tracecat.registry.actions.service.TierService.get_effective_entitlements",
                new=fake_effective_entitlements,
            ),
            patch(
                "tracecat.service.is_org_entitled",
                new=fake_is_org_entitled,
            ),
            patch.object(
                registry_resolver,
                "get_async_session_tenant_context_manager",
                _tenant_cm,
            ),
        ):
            results = await asyncio.gather(
                fetch_org_views(role_a, repo_a_id, org_a_action, lock_a),
                fetch_org_views(role_b, repo_b_id, org_b_action, lock_b),
                fetch_org_views(role_a, repo_a_id, org_a_action, lock_a),
                fetch_org_views(role_b, repo_b_id, org_b_action, lock_b),
            )

        for list_a, repo_a_names, module_a in (results[0], results[2]):
            assert org_a_action in list_a
            assert gated_action in list_a
            assert platform_action in list_a
            assert org_b_action not in list_a
            assert repo_a_names == {org_a_action}
            assert module_a == "tenant_a.module"

        for list_b, repo_b_names, module_b in (results[1], results[3]):
            assert org_b_action in list_b
            assert platform_action in list_b
            assert org_a_action not in list_b
            assert gated_action not in list_b
            assert repo_b_names == {org_b_action}
            assert module_b == "tenant_b.module"
    finally:
        async with session_factory() as cleanup_session:
            for repo_id in (repo_a_id, repo_b_id):
                if repo_id is None:
                    continue
                repo = await cleanup_session.scalar(
                    select(RegistryRepository).where(RegistryRepository.id == repo_id)
                )
                if repo is not None:
                    repo.current_version_id = None
                    await cleanup_session.flush()
                    await cleanup_session.delete(repo)
            if created_platform_version_id is not None:
                platform_repo = await cleanup_session.scalar(
                    select(PlatformRegistryRepository).where(
                        PlatformRegistryRepository.origin == DEFAULT_REGISTRY_ORIGIN
                    )
                )
                if platform_repo is not None:
                    platform_repo.current_version_id = prev_platform_version_id
                    await cleanup_session.flush()
                await cleanup_session.execute(
                    delete(PlatformRegistryVersion).where(
                        PlatformRegistryVersion.id == created_platform_version_id
                    )
                )
            org_b_row = await cleanup_session.scalar(
                select(Organization).where(Organization.id == org_b_id)
            )
            if org_b_row is not None:
                await cleanup_session.delete(org_b_row)
            await cleanup_session.commit()
        await engine.dispose()
