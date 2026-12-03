"""Unit and isolation tests for shared registry manifest and action-list caches."""

from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, patch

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
from tracecat.exceptions import RegistryError
from tracecat.executor import registry_resolver
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.manifest_cache import (
    CachedManifest,
    RegistryManifestCache,
    parse_manifest_json,
)
from tracecat.registry.versions.schemas import RegistryVersionManifest
from tracecat.tiers.schemas import EffectiveEntitlements


def _make_manifest_dict(action_names: list[str], *, origin: str) -> dict:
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
                "module": "test.module",
                "name": name,
            },
        }
    return {"schema_version": "1.0", "actions": actions}


def _make_cached(
    action_names: list[str] | None = None,
    *,
    origin: str = DEFAULT_REGISTRY_ORIGIN,
    json_size: int | None = None,
    version_id: uuid.UUID | None = None,
) -> CachedManifest:
    manifest = RegistryVersionManifest.model_validate(
        _make_manifest_dict(action_names or [], origin=origin)
    )
    raw = manifest.model_dump_json()
    return CachedManifest(
        manifest=manifest,
        json_size=len(raw) if json_size is None else json_size,
        version_id=version_id,
    )


async def _seed_platform_registry(
    session: AsyncSession,
    *,
    origin: str,
    version: str,
    action_names: list[str],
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
        manifest=_make_manifest_dict(action_names, origin=origin),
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
        manifest=_make_manifest_dict(action_names, origin=origin),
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


class TestRegistryManifestCacheUnit:
    """Pure unit tests for RegistryManifestCache invariants and edge cases."""

    def test_platform_and_org_caches_are_strictly_separate(self) -> None:
        cache = RegistryManifestCache(
            platform_max_entries=2, org_max_json_bytes=4096, org_max_entries=4
        )
        org_id = uuid.uuid4()
        platform_entry = _make_cached(version_id=uuid.uuid4())
        org_entry = _make_cached(version_id=uuid.uuid4())

        cache.put_platform(DEFAULT_REGISTRY_ORIGIN, "v1", platform_entry)
        cache.put_org(org_id, DEFAULT_REGISTRY_ORIGIN, "v1", org_entry)

        assert cache.get_platform(DEFAULT_REGISTRY_ORIGIN, "v1") is platform_entry
        assert cache.get_org(org_id, DEFAULT_REGISTRY_ORIGIN, "v1") is org_entry
        assert cache.get_org(uuid.uuid4(), DEFAULT_REGISTRY_ORIGIN, "v1") is None

    def test_org_cache_enforces_byte_entry_and_zero_bounds(self) -> None:
        zero_cache = RegistryManifestCache(
            platform_max_entries=0, org_max_json_bytes=0, org_max_entries=0
        )
        org_id = uuid.uuid4()
        sample = _make_cached(json_size=10, version_id=uuid.uuid4())
        zero_cache.put_platform(DEFAULT_REGISTRY_ORIGIN, "v1", sample)
        zero_cache.put_org(org_id, "custom", "v1", sample)
        assert zero_cache.get_platform(DEFAULT_REGISTRY_ORIGIN, "v1") is None
        assert zero_cache.get_org(org_id, "custom", "v1") is None

        cache = RegistryManifestCache(
            platform_max_entries=2, org_max_json_bytes=100, org_max_entries=2
        )
        org_a, org_b, org_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        oversized = _make_cached(json_size=101, version_id=uuid.uuid4())
        cache.put_org(org_a, "custom", "oversized", oversized)
        assert cache.get_org(org_a, "custom", "oversized") is None

        e1 = _make_cached(json_size=10, version_id=uuid.uuid4())
        e2 = _make_cached(json_size=10, version_id=uuid.uuid4())
        e3 = _make_cached(json_size=10, version_id=uuid.uuid4())
        cache.put_org(org_a, "custom", "v1", e1)
        cache.put_org(org_b, "custom", "v1", e2)
        cache.put_org(org_c, "custom", "v1", e3)
        assert cache.get_org(org_a, "custom", "v1") is None
        assert cache.get_org(org_b, "custom", "v1") is e2
        assert cache.get_org(org_c, "custom", "v1") is e3

    def test_put_preserves_identity_for_same_version_id_and_replaces_on_change(
        self,
    ) -> None:
        cache = RegistryManifestCache()
        v1_id = uuid.uuid4()
        v2_id = uuid.uuid4()
        first = _make_cached(version_id=v1_id)
        duplicate = _make_cached(version_id=v1_id)
        replacement = _make_cached(version_id=v2_id)

        assert cache.put_platform(DEFAULT_REGISTRY_ORIGIN, "v1", first) is first
        # Same version_id keeps the existing object so weak-keyed impl caches survive.
        assert cache.put_platform(DEFAULT_REGISTRY_ORIGIN, "v1", duplicate) is first
        assert (
            cache.get_platform(DEFAULT_REGISTRY_ORIGIN, "v1", version_id=v1_id) is first
        )
        # Mismatched version_id (e.g. force-sync) misses and replaces cleanly.
        assert (
            cache.get_platform(DEFAULT_REGISTRY_ORIGIN, "v1", version_id=v2_id) is None
        )
        assert (
            cache.put_platform(DEFAULT_REGISTRY_ORIGIN, "v1", replacement)
            is replacement
        )
        assert (
            cache.get_platform(DEFAULT_REGISTRY_ORIGIN, "v1", version_id=v2_id)
            is replacement
        )

    @pytest.mark.anyio
    async def test_coalesced_load_is_safe_under_eager_task_factory(self) -> None:
        """Temporal workers enable asyncio.eager_task_factory; sync returns/errors must not fail."""
        loop = asyncio.get_running_loop()
        previous_factory = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        cache = RegistryManifestCache()
        entry = _make_cached(version_id=uuid.uuid4())

        async def eager_success() -> CachedManifest:
            return entry

        async def eager_failure() -> CachedManifest:
            raise RegistryError("immediate failure")

        try:
            with pytest.raises(RegistryError, match="immediate failure"):
                await cache.get_or_load_platform(
                    DEFAULT_REGISTRY_ORIGIN, "fail-v1", eager_failure
                )
            assert cache._inflight_platform == {}

            loaded = await cache.get_or_load_platform(
                DEFAULT_REGISTRY_ORIGIN, "ok-v1", eager_success
            )
            assert loaded is entry
            assert cache._inflight_platform == {}
            assert cache.get_platform(DEFAULT_REGISTRY_ORIGIN, "ok-v1") is entry
        finally:
            loop.set_task_factory(previous_factory)

    @pytest.mark.anyio
    async def test_clear_prevents_inflight_load_from_repopulating_cache(self) -> None:
        cache = RegistryManifestCache()
        started = asyncio.Event()
        release = asyncio.Event()
        stale_entry = _make_cached(version_id=uuid.uuid4())

        async def slow_load() -> CachedManifest:
            started.set()
            await release.wait()
            return stale_entry

        task = asyncio.create_task(
            cache.get_or_load_platform(DEFAULT_REGISTRY_ORIGIN, "v1", slow_load)
        )
        await started.wait()
        cache.clear()
        release.set()
        result = await task

        assert result is stale_entry
        assert cache.get_platform(DEFAULT_REGISTRY_ORIGIN, "v1") is None


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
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
        "tracecat.registry.manifest_cache.parse_manifest_json",
        wraps=parse_manifest_json,
    ) as mock_parse:
        first = await service.list_actions_from_index_by_repository(repo.id)
        second = await service.list_actions_from_index_by_repository(repo.id)

    assert {action.action for action in first} == set(action_names)
    assert {action.action for action in second} == set(action_names)
    # 5 actions in the repository, 2 calls total -> manifest parsed exactly once.
    mock_parse.assert_called_once()


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_force_sync_reusing_same_version_string_supersedes_cached_manifest(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Deleting and recreating the same (origin, version) must not serve stale manifests."""
    origin = "git+ssh://git@github.com/acme/force-sync.git"
    version = "same-commit-sha"
    old_action = "acme.force.old_action"
    new_action = "acme.force.new_action"

    repo = await _seed_org_registry(
        session,
        role=svc_role,
        origin=origin,
        version=version,
        action_names=[old_action],
    )
    old_version_id = repo.current_version_id
    assert old_version_id is not None

    service = RegistryActionsService(session, role=svc_role)
    with patch.object(service, "has_entitlement", new=AsyncMock(return_value=True)):
        before = await service.list_actions_from_index_by_repository(repo.id)
    assert [action.action for action in before] == [old_action]

    # Simulate force-sync: delete old RegistryVersion and create a new row with
    # the exact same (origin, version) string and a new UUID id.
    repo.current_version_id = None
    await session.flush()
    await session.execute(
        delete(RegistryVersion).where(RegistryVersion.id == old_version_id)
    )
    replacement = RegistryVersion(
        organization_id=svc_role.organization_id,
        repository_id=repo.id,
        version=version,
        manifest=_make_manifest_dict([new_action], origin=origin),
        tarball_uri="s3://org/force-sync-v2.tar.gz",
    )
    session.add(replacement)
    await session.flush()
    repo.current_version_id = replacement.id
    session.add(
        RegistryIndex(
            organization_id=svc_role.organization_id,
            registry_version_id=replacement.id,
            namespace="acme.force",
            name="new_action",
            action_type="udf",
            description="New action after force sync",
            options={"include_in_schema": True},
        )
    )
    await session.commit()

    with patch.object(service, "has_entitlement", new=AsyncMock(return_value=True)):
        after = await service.list_actions_from_index_by_repository(repo.id)
    assert [action.action for action in after] == [new_action]


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_shared_manifest_cache_reuses_entry_between_service_and_resolver(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_name = "acme.shared.cross_layer"
    version = "platform-cross-layer-1.0"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version=version,
        action_names=[action_name],
    )

    service = RegistryActionsService(session, role=svc_role)
    service_result = await service.get_action_from_index(action_name)
    assert service_result is not None

    lock = RegistryLock(
        origins={DEFAULT_REGISTRY_ORIGIN: version},
        actions={action_name: DEFAULT_REGISTRY_ORIGIN},
    )
    assert svc_role.organization_id is not None
    with patch.object(
        registry_resolver,
        "_load_manifest_entry",
        side_effect=AssertionError("resolver should hit shared manifest cache"),
    ):
        resolved = await registry_resolver.resolve_action(
            action_name, lock, organization_id=svc_role.organization_id
        )

    assert resolved.type == "udf"
    assert resolved.action_name == action_name
    assert resolved.origin == DEFAULT_REGISTRY_ORIGIN


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_list_minimal_actions_json_caches_and_invalidates_on_version_origin_entitlement_and_locked(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    base_action = "acme.cache.base"
    gated_action = "acme.cache.gated"
    custom_action = "acme.cache.custom"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-json-v1",
        action_names=[base_action],
    )
    platform_repo = await session.scalar(
        select(PlatformRegistryRepository).where(
            PlatformRegistryRepository.origin == DEFAULT_REGISTRY_ORIGIN
        )
    )
    assert platform_repo is not None and platform_repo.current_version_id is not None
    session.add(
        PlatformRegistryIndex(
            registry_version_id=platform_repo.current_version_id,
            namespace="acme.cache",
            name="gated",
            action_type="udf",
            description="Gated action",
            options={
                "include_in_schema": True,
                "required_entitlements": ["case_addons"],
            },
        )
    )
    await session.commit()

    custom_repo = await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@github.com/acme/original-origin.git",
        version="custom-v1",
        action_names=[custom_action],
    )

    unlocked_entitlements = EffectiveEntitlements(
        custom_registry=True, case_addons=False
    )
    entitled_entitlements = EffectiveEntitlements(
        custom_registry=True, case_addons=True
    )

    with patch(
        "tracecat.registry.actions.service.TierService.get_effective_entitlements",
        new=AsyncMock(return_value=unlocked_entitlements),
    ):
        svc1 = RegistryActionsService(session, role=svc_role)
        with patch.object(
            svc1,
            "list_actions_from_index",
            wraps=svc1.list_actions_from_index,
        ) as mock_list_first:
            first_bytes = await svc1.list_minimal_actions_json(include_locked=False)
        mock_list_first.assert_awaited_once()

        # Second call with same versions/origins/entitlements/include_locked hits cache.
        svc2 = RegistryActionsService(session, role=svc_role)
        with patch.object(
            svc2,
            "list_actions_from_index",
            side_effect=AssertionError("should hit actions list JSON cache"),
        ):
            second_bytes = await svc2.list_minimal_actions_json(include_locked=False)
        assert second_bytes == first_bytes
        items_unlocked = {item["action"]: item for item in json.loads(second_bytes)}
        assert base_action in items_unlocked
        assert gated_action not in items_unlocked
        assert (
            items_unlocked[custom_action]["origin"]
            == "git+ssh://git@github.com/acme/original-origin.git"
        )

        # Mutating repository origin without changing current_version_id invalidates cache.
        custom_repo.origin = "git+ssh://git@github.com/acme/renamed-origin.git"
        await session.commit()
        renamed_bytes = await RegistryActionsService(
            session, role=svc_role
        ).list_minimal_actions_json(include_locked=False)
        renamed_items = {item["action"]: item for item in json.loads(renamed_bytes)}
        assert (
            renamed_items[custom_action]["origin"]
            == "git+ssh://git@github.com/acme/renamed-origin.git"
        )

        # include_locked=True uses a separate cache key and exposes locked action.
        locked_bytes = await RegistryActionsService(
            session, role=svc_role
        ).list_minimal_actions_json(include_locked=True)
        locked_by_name = {item["action"]: item for item in json.loads(locked_bytes)}
        assert locked_by_name[gated_action]["availability"]["locked"] is True

    # Entitlement change produces a new cache key and unlocks the gated action.
    with patch(
        "tracecat.registry.actions.service.TierService.get_effective_entitlements",
        new=AsyncMock(return_value=entitled_entitlements),
    ):
        entitled_bytes = await RegistryActionsService(
            session, role=svc_role
        ).list_minimal_actions_json(include_locked=False)
        entitled_names = {item["action"] for item in json.loads(entitled_bytes)}
        assert gated_action in entitled_names

        # Upgrading platform version invalidates automatically.
        v2_action = "acme.cache.v2_only"
        await _seed_platform_registry(
            session,
            origin=DEFAULT_REGISTRY_ORIGIN,
            version="platform-json-v2",
            action_names=[base_action, v2_action],
        )
        v2_bytes = await RegistryActionsService(
            session, role=svc_role
        ).list_minimal_actions_json(include_locked=False)
        v2_names = {item["action"] for item in json.loads(v2_bytes)}
        assert v2_action in v2_names


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_concurrent_orgs_with_distinct_custom_registries_and_entitlements_have_zero_leakage(
    svc_role: Role,
) -> None:
    """Gate B1 negative test: concurrent orgs never share manifest or actions-list caches."""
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
            )
            repo_b = await _seed_org_registry(
                seed_session,
                role=role_b,
                origin=shared_custom_origin,
                version="v1",
                action_names=[org_b_action],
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

        async def fetch_org_views(
            role: Role, repo_id: uuid.UUID
        ) -> tuple[set[str], set[str]]:
            async with session_factory() as org_session:
                svc = RegistryActionsService(org_session, role=role)
                list_bytes = await svc.list_minimal_actions_json(include_locked=False)
                repo_actions = await svc.list_actions_from_index_by_repository(repo_id)
            list_names = {item["action"] for item in json.loads(list_bytes)}
            repo_names = {item.action for item in repo_actions}
            return list_names, repo_names

        with patch(
            "tracecat.registry.actions.service.TierService.get_effective_entitlements",
            new=fake_effective_entitlements,
        ):
            # Fire interleaved concurrent calls from both orgs on the same process.
            results = await asyncio.gather(
                fetch_org_views(role_a, repo_a_id),
                fetch_org_views(role_b, repo_b_id),
                fetch_org_views(role_a, repo_a_id),
                fetch_org_views(role_b, repo_b_id),
            )

        for list_a, repo_a_names in (results[0], results[2]):
            assert org_a_action in list_a
            assert gated_action in list_a
            assert platform_action in list_a
            assert org_b_action not in list_a
            assert repo_a_names == {org_a_action}

        for list_b, repo_b_names in (results[1], results[3]):
            assert org_b_action in list_b
            assert platform_action in list_b
            assert org_a_action not in list_b
            assert gated_action not in list_b
            assert repo_b_names == {org_b_action}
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
