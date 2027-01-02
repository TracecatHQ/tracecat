from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from unittest.mock import AsyncMock, patch

import orjson
import pytest
from cachetools import LRUCache, TTLCache
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat.agent.preset.tool_policy import PresetToolPolicyService
from tracecat.auth.types import Role
from tracecat.db.models import (
    PlatformRegistryIndex,
    PlatformRegistryRepository,
    PlatformRegistryVersion,
    RegistryIndex,
    RegistryRepository,
    RegistryVersion,
)
from tracecat.registry.actions import service as registry_actions_service
from tracecat.registry.actions.schemas import RegistryActionReadMinimal
from tracecat.registry.actions.service import (
    RegistryActionsService,
    _ActionMetadataRow,
    _CachedOrgManifest,
)
from tracecat.registry.actions.types import IndexEntry
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.lock.service import RegistryLockService
from tracecat.registry.versions.schemas import RegistryVersionManifest

pytestmark = pytest.mark.usefixtures("db")


def _make_manifest(action_names: list[str], *, origin: str) -> dict:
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
    return {"version": "1.0", "actions": actions}


async def _seed_platform_registry(
    session: AsyncSession,
    *,
    origin: str,
    version: str,
    action_names: list[str],
    options: dict | None = None,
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
        manifest=_make_manifest(action_names, origin=origin),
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
                options=options or {"include_in_schema": True},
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
    options: dict | None = None,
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
        manifest=_make_manifest(action_names, origin=origin),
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
                options=options or {"include_in_schema": True},
            )
        )
    await session.commit()
    return repo


@pytest.mark.anyio
async def test_index_list_hides_custom_actions_without_entitlement(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    shared_action = "acme.test.shared"
    custom_only_action = "acme.test.custom_only"
    custom_origin = "git+ssh://git@github.com/acme/custom-registry.git"

    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=[shared_action],
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin=custom_origin,
        version="org-1.0",
        action_names=[shared_action, custom_only_action],
    )

    service = RegistryActionsService(session, role=svc_role)
    with patch.object(
        service, "has_entitlement", new=AsyncMock(return_value=False)
    ) as mock_has_entitlement:
        entries = await service.list_actions_from_index(namespace="acme.test")

    actions_to_origin = {
        f"{entry.namespace}.{entry.name}": origin for entry, origin in entries
    }
    assert actions_to_origin[shared_action] == DEFAULT_REGISTRY_ORIGIN
    assert custom_only_action not in actions_to_origin
    mock_has_entitlement.assert_awaited_once()


class _Clock:
    """A manual timer for the registry state TTL cache."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def expire_registry_state(self) -> None:
        self.now += registry_actions_service.REGISTRY_STATE_CACHE_TTL_SECONDS


@pytest.fixture
def registry_state_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """An empty registry state cache for one test, on a manual clock."""
    clock = _Clock()
    monkeypatch.setattr(
        registry_actions_service,
        "_registry_states",
        TTLCache(
            maxsize=registry_actions_service.REGISTRY_STATE_CACHE_MAX_ORGS,
            ttl=registry_actions_service.REGISTRY_STATE_CACHE_TTL_SECONDS,
            timer=clock,
        ),
    )
    return clock


@pytest.fixture
def action_lists(
    monkeypatch: pytest.MonkeyPatch,
    registry_state_clock: _Clock,
) -> LRUCache[object, bytes]:  # ty: ignore[invalid-type-form]
    """An empty minimal action list cache for one test."""
    cache: LRUCache[object, bytes] = LRUCache(  # ty: ignore[invalid-type-form]
        maxsize=registry_actions_service.ACTION_LIST_CACHE_MAX_BYTES, getsizeof=len
    )
    monkeypatch.setattr(registry_actions_service, "_action_lists", cache)
    return cache


def _listed_actions(payload: bytes) -> dict[str, dict]:
    return {
        f"{item['namespace']}.{item['name']}": item for item in orjson.loads(payload)
    }


@pytest.mark.anyio
async def test_minimal_action_list_is_cached_until_registry_version_changes(
    svc_role: Role,
    session: AsyncSession,
    action_lists: LRUCache[object, bytes],  # ty: ignore[invalid-type-form]
    registry_state_clock: _Clock,
) -> None:
    origin = DEFAULT_REGISTRY_ORIGIN
    await _seed_platform_registry(
        session, origin=origin, version="list-1.0", action_names=["acme.list.one"]
    )
    service = RegistryActionsService(session, role=svc_role)
    first = await service.list_minimal_actions_json()
    assert "acme.list.one" in _listed_actions(first)

    async def list_without_reads() -> bytes:
        """List with every database read on the hit path refused."""
        refused = AssertionError("a hit within the state TTL must not read")
        with (
            patch.object(
                RegistryActionsService, "list_actions_from_index", side_effect=refused
            ),
            patch.object(
                RegistryActionsService,
                "_current_repository_states",
                side_effect=refused,
            ),
            patch.object(
                RegistryActionsService,
                "_get_enabled_entitlements",
                side_effect=refused,
            ),
            patch.object(
                RegistryActionsService,
                "_is_custom_registry_enabled",
                side_effect=refused,
            ),
        ):
            return await RegistryActionsService(
                session, role=svc_role
            ).list_minimal_actions_json()

    assert await list_without_reads() == first

    # A sync moves the repository to a new version. Until the registry state
    # expires the old list is still served; then the new version misses.
    await _seed_platform_registry(
        session, origin=origin, version="list-2.0", action_names=["acme.list.two"]
    )
    assert await list_without_reads() == first
    registry_state_clock.expire_registry_state()
    synced = await RegistryActionsService(
        session, role=svc_role
    ).list_minimal_actions_json()
    assert "acme.list.two" in _listed_actions(synced)
    assert "acme.list.one" not in _listed_actions(synced)
    assert len(action_lists) == 2


@pytest.mark.anyio
async def test_minimal_action_list_cache_is_keyed_by_entitlements_and_locked_flag(
    svc_role: Role,
    session: AsyncSession,
    action_lists: LRUCache[object, bytes],  # ty: ignore[invalid-type-form]
    registry_state_clock: _Clock,
) -> None:
    action_name = "acme.gated.action"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="gated-1.0",
        action_names=[action_name],
        options={"include_in_schema": True, "required_entitlements": ["case_addons"]},
    )

    async def list_with(entitlements: set[str], *, include_locked: bool) -> bytes:
        with patch.object(
            RegistryActionsService,
            "_get_enabled_entitlements",
            new=AsyncMock(return_value=entitlements),
        ):
            return await RegistryActionsService(
                session, role=svc_role
            ).list_minimal_actions_json(include_locked=include_locked)

    assert action_name not in _listed_actions(
        await list_with(set(), include_locked=False)
    )
    locked = _listed_actions(await list_with(set(), include_locked=True))
    assert locked[action_name]["availability"] == {
        "locked": True,
        "missing_entitlements": ["case_addons"],
    }
    # An entitlement grant shows up once the registry state expires.
    assert action_name not in _listed_actions(
        await list_with({"case_addons"}, include_locked=False)
    )
    registry_state_clock.expire_registry_state()
    entitled = _listed_actions(await list_with({"case_addons"}, include_locked=False))
    assert entitled[action_name]["availability"]["locked"] is False
    # The entitlement change does not reuse the list cached without it.
    registry_state_clock.expire_registry_state()
    assert action_name not in _listed_actions(
        await list_with(set(), include_locked=False)
    )
    assert len(action_lists) == 3


@pytest.mark.anyio
async def test_minimal_action_list_cache_misses_when_repository_origin_changes(
    svc_role: Role,
    session: AsyncSession,
    action_lists: LRUCache[object, bytes],  # ty: ignore[invalid-type-form]
    registry_state_clock: _Clock,
) -> None:
    action_name = "acme.moved.action"
    old_origin = "git+ssh://git@github.com/acme/old-registry.git"
    new_origin = "git+ssh://git@github.com/acme/new-registry.git"
    repo = await _seed_org_registry(
        session,
        role=svc_role,
        origin=old_origin,
        version="moved-1.0",
        action_names=[action_name],
    )

    async def list_actions() -> dict[str, dict]:
        return _listed_actions(
            await RegistryActionsService(
                session, role=svc_role
            ).list_minimal_actions_json()
        )

    with patch.object(
        RegistryActionsService, "has_entitlement", new=AsyncMock(return_value=True)
    ):
        assert (await list_actions())[action_name]["origin"] == old_origin
        # An origin update keeps the repository ID and current version.
        await session.execute(
            update(RegistryRepository)
            .where(RegistryRepository.id == repo.id)
            .values(origin=new_origin)
        )
        await session.commit()
        registry_state_clock.expire_registry_state()
        assert (await list_actions())[action_name]["origin"] == new_origin
    assert len(action_lists) == 2


@pytest.mark.anyio
async def test_minimal_action_list_cache_never_crosses_organizations(
    svc_role: Role,
    session: AsyncSession,
    action_lists: LRUCache[object, bytes],  # ty: ignore[invalid-type-form]
    registry_state_clock: _Clock,
) -> None:
    private_action = "acme.private.listed"
    shared_action = "acme.shared.listed"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="shared-1.0",
        action_names=[shared_action],
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@github.com/acme/private-list-registry.git",
        version="private-1.0",
        action_names=[private_action],
    )
    owner = RegistryActionsService(session, role=svc_role)
    other_role = svc_role.model_copy(update={"organization_id": uuid.uuid4()})
    third_role = svc_role.model_copy(update={"organization_id": uuid.uuid4()})

    with patch.object(
        RegistryActionsService, "has_entitlement", new=AsyncMock(return_value=True)
    ):
        owned = _listed_actions(await owner.list_minimal_actions_json())
        other = _listed_actions(
            await RegistryActionsService(
                session, role=other_role
            ).list_minimal_actions_json()
        )
        third = await RegistryActionsService(
            session, role=third_role
        ).list_minimal_actions_json()

    assert {private_action, shared_action} <= owned.keys()
    assert private_action not in other
    assert shared_action in other
    # Two organizations with the same registries still get their own entries.
    assert _listed_actions(third) == other
    assert len(action_lists) == 3

    # Losing custom registry access hides the org's own actions once the
    # registry state expires (the negative cross-org case is tested below).
    registry_state_clock.expire_registry_state()
    with patch.object(
        RegistryActionsService, "has_entitlement", new=AsyncMock(return_value=False)
    ):
        revoked = _listed_actions(
            await RegistryActionsService(
                session, role=svc_role
            ).list_minimal_actions_json()
        )
    assert private_action not in revoked
    assert shared_action in revoked


@pytest.mark.anyio
async def test_registry_state_cache_never_crosses_organizations(
    svc_role: Role,
    session: AsyncSession,
    action_lists: LRUCache[object, bytes],  # ty: ignore[invalid-type-form]
    registry_state_clock: _Clock,
) -> None:
    """Within the TTL each organization still lists with its own state."""
    gated_action = "acme.gated.per_org"
    private_action = "acme.private.per_org"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="per-org-1.0",
        action_names=[gated_action],
        options={"include_in_schema": True, "required_entitlements": ["case_addons"]},
    )
    private_repo = await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@github.com/acme/per-org-registry.git",
        version="per-org-private-1.0",
        action_names=[private_action],
    )
    owner_id = svc_role.organization_id
    assert owner_id is not None
    other_id = uuid.uuid4()
    other_role = svc_role.model_copy(update={"organization_id": other_id})

    async def entitlements_for(self: RegistryActionsService) -> set[str]:
        return {"case_addons"} if self.organization_id == owner_id else set()

    async def custom_registry_for(self: RegistryActionsService) -> bool:
        return self.organization_id == owner_id

    async def list_for(role: Role) -> dict[str, dict]:
        return _listed_actions(
            await RegistryActionsService(session, role=role).list_minimal_actions_json()
        )

    with (
        patch.object(
            RegistryActionsService, "_get_enabled_entitlements", new=entitlements_for
        ),
        patch.object(
            RegistryActionsService,
            "_is_custom_registry_enabled",
            new=custom_registry_for,
        ),
    ):
        # Interleave the two orgs without letting either state expire.
        assert {gated_action, private_action} <= (await list_for(svc_role)).keys()
        other = await list_for(other_role)
        assert gated_action not in other
        assert private_action not in other
        assert {gated_action, private_action} <= (await list_for(svc_role)).keys()
        assert gated_action not in await list_for(other_role)

    states = registry_actions_service._registry_states
    assert set(states) == {owner_id, other_id}
    owner_state = states[owner_id]
    other_state = states[other_id]
    assert owner_state.entitlements == {"case_addons"}
    assert owner_state.custom_registry_enabled is True
    assert other_state.entitlements == frozenset()
    assert other_state.custom_registry_enabled is False
    assert private_repo.id in {repo.id for repo in owner_state.repositories}
    assert private_repo.id not in {repo.id for repo in other_state.repositories}


@pytest.mark.anyio
async def test_index_lookups_pick_the_action_runs_use(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Every lookup agrees with lock resolution: custom wins, core stays builtin."""
    custom_origin = "git+ssh://git@example.com/acme/custom-registry.git"
    expected = {
        "tools.acme.lookup": custom_origin,
        "core.acme.lookup": DEFAULT_REGISTRY_ORIGIN,
    }
    names = list(expected)
    # Unselect the org-level builtin repository that registry_version_with_manifest
    # commits: it would hide the platform version. Production has no such rows.
    await session.execute(
        update(RegistryRepository)
        .where(RegistryRepository.origin == DEFAULT_REGISTRY_ORIGIN)
        .values(current_version_id=None)
    )
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=names,
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin=custom_origin,
        version="org-1.0",
        action_names=names,
    )

    service = RegistryActionsService(session, role=svc_role)
    listed = await service.list_actions_from_index(include_keys=set(names))
    searched = await service.search_actions_from_index("acme.lookup")
    batch = await service.get_actions_from_index(names)
    single = {name: await service.get_action_from_index(name) for name in names}
    lock = await RegistryLockService(session, role=svc_role).resolve_lock_with_bindings(
        set(names)
    )

    assert {f"{e.namespace}.{e.name}": origin for e, origin in listed} == expected
    assert {f"{e.namespace}.{e.name}": origin for e, origin in searched} == expected
    assert {name: result.origin for name, result in batch.items()} == expected
    assert {name: r.origin for name, r in single.items() if r is not None} == expected
    assert lock.actions == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("action_name", "custom_wins"),
    [("tools.acme.replaced", True), ("core.acme.replaced", False)],
)
async def test_lookups_pick_the_used_action_before_filtering(
    svc_role: Role,
    session: AsyncSession,
    action_name: str,
    custom_wins: bool,
) -> None:
    """A search or visibility filter never brings back the action runs don't use."""
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=[action_name],
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@example.com/acme/custom-registry.git",
        version="org-1.0",
        action_names=[action_name],
        options={"include_in_schema": False},
    )

    service = RegistryActionsService(session, role=svc_role)
    # Seeded descriptions are "Org action <name>" and "Platform action <name>".
    org_text = await service.search_actions_from_index(f"org action {action_name}")
    builtin_text = await service.search_actions_from_index(
        f"platform action {action_name}"
    )
    visible = await service.list_actions_from_index(include_keys={action_name})

    assert [bool(org_text), bool(builtin_text), bool(visible)] == (
        [True, False, False] if custom_wins else [False, True, True]
    )


@pytest.mark.anyio
async def test_lookups_mark_custom_actions_that_replace_a_builtin(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Only a custom action used instead of a built-in one carries the marker."""
    replaced, custom_only = "tools.acme.replaced", "tools.acme.custom_only"
    protected, builtin_only = "core.acme.protected", "tools.acme.builtin_only"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=[replaced, protected, builtin_only],
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@example.com/acme/custom-registry.git",
        version="org-1.0",
        action_names=[replaced, protected, custom_only],
    )
    names = [replaced, custom_only, protected, builtin_only]
    expected = {name: name == replaced for name in names}

    service = RegistryActionsService(session, role=svc_role)
    listed = await service.list_actions_from_index(include_keys=set(names))
    searched = await service.search_actions_from_index(".acme.")
    batch = await service.get_actions_from_index(names)
    single = [await service.get_action_from_index(name) for name in names]

    def marks(entries: Iterable[IndexEntry]) -> dict[str, bool]:
        return {f"{e.namespace}.{e.name}": e.replaces_builtin for e in entries}

    assert marks(entry for entry, _ in listed) == expected
    assert marks(entry for entry, _ in searched) == expected
    assert marks(result.index_entry for result in batch.values()) == expected
    assert marks(r.index_entry for r in single if r is not None) == expected
    api = [RegistryActionReadMinimal.from_index(*item) for item in listed]
    assert {read.action: read.replaces_builtin for read in api} == expected

    # Without the custom registry entitlement the built-in one is used.
    service = RegistryActionsService(session, role=svc_role)
    service.has_entitlement = AsyncMock(return_value=False)
    listed = await service.list_actions_from_index(include_keys={replaced})
    assert marks(entry for entry, _ in listed) == {replaced: False}


@pytest.mark.anyio
async def test_get_action_from_index_uses_platform_fallback_without_entitlement(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    shared_action = "acme.detail.shared"
    custom_only_action = "acme.detail.custom_only"
    custom_origin = "git+ssh://git@github.com/acme/custom-registry.git"

    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=[shared_action],
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin=custom_origin,
        version="org-1.0",
        action_names=[shared_action, custom_only_action],
    )

    service = RegistryActionsService(session, role=svc_role)
    with patch.object(service, "has_entitlement", new=AsyncMock(return_value=False)):
        shared = await service.get_action_from_index(shared_action)
        custom_only = await service.get_action_from_index(custom_only_action)

    assert shared is not None
    assert shared.origin == DEFAULT_REGISTRY_ORIGIN
    assert custom_only is None


@pytest.mark.anyio
async def test_get_actions_from_index_filters_custom_and_keeps_platform_fallback(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    shared_action = "acme.batch.shared"
    custom_only_action = "acme.batch.custom_only"
    custom_origin = "git+ssh://git@github.com/acme/custom-registry.git"

    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=[shared_action],
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin=custom_origin,
        version="org-1.0",
        action_names=[shared_action, custom_only_action],
    )

    service = RegistryActionsService(session, role=svc_role)
    with patch.object(service, "has_entitlement", new=AsyncMock(return_value=False)):
        results = await service.get_actions_from_index(
            [shared_action, custom_only_action]
        )

    assert set(results.keys()) == {shared_action}
    assert results[shared_action].origin == DEFAULT_REGISTRY_ORIGIN


@pytest.mark.anyio
async def test_get_actions_from_index_reuses_manifest_for_same_version(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_names = ["acme.batch.first", "acme.batch.second"]
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-shared-manifest",
        action_names=action_names,
    )

    service = RegistryActionsService(session, role=svc_role)
    results = await service.get_actions_from_index(action_names)

    assert set(results) == set(action_names)
    assert results[action_names[0]].manifest is results[action_names[1]].manifest


@pytest.mark.anyio
async def test_get_actions_from_index_reuses_manifest_across_services(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_name = "acme.cached.action"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-cached-manifest",
        action_names=[action_name],
    )

    first = await RegistryActionsService(session, role=svc_role).get_actions_from_index(
        [action_name]
    )
    service = RegistryActionsService(session, role=svc_role)
    with patch.object(
        RegistryVersionManifest,
        "model_validate",
        side_effect=AssertionError("manifest parsed again"),
    ):
        second = await service.get_actions_from_index([action_name])

    assert second[action_name].manifest is first[action_name].manifest


@pytest.mark.anyio
async def test_get_action_from_index_reuses_cached_manifest(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_name = "acme.cached.single"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-cached-single",
        action_names=[action_name],
    )

    batch = await RegistryActionsService(session, role=svc_role).get_actions_from_index(
        [action_name]
    )
    service = RegistryActionsService(session, role=svc_role)
    with patch.object(
        RegistryVersionManifest,
        "model_validate",
        side_effect=AssertionError("manifest parsed again"),
    ):
        single = await service.get_action_from_index(action_name)

    assert single is not None
    assert single.manifest is batch[action_name].manifest


@pytest.mark.anyio
async def test_org_manifest_larger_than_cache_bound_is_served_uncached(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_names = ["acme.large.first", "acme.large.second"]
    await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@github.com/acme/large-registry.git",
        version="large-1.0",
        action_names=action_names,
    )
    org_manifests: LRUCache[tuple[uuid.UUID, uuid.UUID], _CachedOrgManifest] = LRUCache(  # ty: ignore[invalid-type-form]
        maxsize=64, getsizeof=lambda entry: entry.json_size
    )
    service = RegistryActionsService(session, role=svc_role)
    with (
        patch(
            "tracecat.registry.actions.service.ORG_MANIFEST_CACHE_MAX_JSON_BYTES", 64
        ),
        patch("tracecat.registry.actions.service._org_manifests", org_manifests),
        patch.object(service, "has_entitlement", new=AsyncMock(return_value=True)),
    ):
        found = await service.get_actions_from_index(action_names)

    assert set(found) == set(action_names)
    assert len(org_manifests) == 0


@pytest.mark.anyio
async def test_org_manifest_with_big_integer_is_served_and_cached(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_name = "acme.bigint.action"
    origin = "git+ssh://git@github.com/acme/bigint-registry.git"
    repo = await _seed_org_registry(
        session,
        role=svc_role,
        origin=origin,
        version="bigint-1.0",
        action_names=[action_name],
    )
    # JSONB keeps integers beyond 64 bits.
    manifest = _make_manifest([action_name], origin=origin)
    manifest["actions"][action_name]["interface"]["expects"] = {
        "type": "object",
        "properties": {"limit": {"type": "integer", "default": 2**128 - 1}},
    }
    await session.execute(
        update(RegistryVersion)
        .where(RegistryVersion.id == repo.current_version_id)
        .values(manifest=manifest)
    )
    await session.commit()
    org_manifests: LRUCache[tuple[uuid.UUID, uuid.UUID], _CachedOrgManifest] = LRUCache(  # ty: ignore[invalid-type-form]
        maxsize=4096, getsizeof=lambda entry: entry.json_size
    )
    service = RegistryActionsService(session, role=svc_role)
    with (
        patch("tracecat.registry.actions.service._org_manifests", org_manifests),
        patch.object(service, "has_entitlement", new=AsyncMock(return_value=True)),
    ):
        found = await service.get_actions_from_index([action_name])

    interface = found[action_name].manifest.actions[action_name].interface
    assert interface["expects"]["properties"]["limit"]["default"] == 2**128 - 1
    assert len(org_manifests) == 1


@pytest.mark.anyio
async def test_org_manifest_nested_beyond_pydantic_json_depth_is_served(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_name = "acme.deep.action"
    origin = "git+ssh://git@github.com/acme/deep-registry.git"
    repo = await _seed_org_registry(
        session,
        role=svc_role,
        origin=origin,
        version="deep-1.0",
        action_names=[action_name],
    )
    # Pydantic's JSON parser rejects this depth; JSONB and json.loads accept it.
    default: object = 2**128 - 1
    for _ in range(250):
        default = {"a": default}
    manifest = _make_manifest([action_name], origin=origin)
    manifest["actions"][action_name]["interface"]["expects"] = {
        "type": "object",
        "properties": {"nested": {"type": "object", "default": default}},
    }
    await session.execute(
        update(RegistryVersion)
        .where(RegistryVersion.id == repo.current_version_id)
        .values(manifest=manifest)
    )
    await session.commit()
    service = RegistryActionsService(session, role=svc_role)
    with patch.object(service, "has_entitlement", new=AsyncMock(return_value=True)):
        found = await service.get_actions_from_index([action_name])

    interface = found[action_name].manifest.actions[action_name].interface
    assert interface["expects"]["properties"]["nested"]["default"] == default


@pytest.mark.anyio
async def test_cached_org_manifest_is_never_served_to_another_org(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    action_name = "acme.private.action"
    await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@github.com/acme/private-registry.git",
        version="private-1.0",
        action_names=[action_name],
    )
    service = RegistryActionsService(session, role=svc_role)
    with patch.object(service, "has_entitlement", new=AsyncMock(return_value=True)):
        found = await service.get_actions_from_index([action_name])
    assert action_name in found
    version_id = await session.scalar(
        select(RegistryVersion.id).where(
            RegistryVersion.organization_id == svc_role.organization_id,
            RegistryVersion.version == "private-1.0",
        )
    )
    assert version_id is not None
    # The other org names the cached version, as a forged index row would.
    row = _ActionMetadataRow(
        id=uuid.uuid4(),
        namespace="acme.private",
        name="action",
        action_type="udf",
        description="Private action",
        default_title=None,
        display_group=None,
        options={},
        doc_url=None,
        author=None,
        deprecated=None,
        registry_version_id=version_id,
        origin="git+ssh://git@github.com/acme/private-registry.git",
        repo_id=uuid.uuid4(),
        source="org",
    )

    other = RegistryActionsService(
        session, role=svc_role.model_copy(update={"organization_id": uuid.uuid4()})
    )
    assert await other._load_action_manifests([row]) == {}


@pytest.mark.anyio
async def test_get_actions_from_index_retries_version_replaced_between_queries(
    svc_role: Role,
) -> None:
    action_name = "acme.batch.replaced"
    origin = f"git+ssh://git@github.com/acme/registry-{uuid.uuid4()}.git"
    engine = create_async_engine(
        TEST_DB_CONFIG.test_url,
        isolation_level="READ COMMITTED",
        poolclass=NullPool,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    repository_id: uuid.UUID | None = None

    try:
        async with session_factory() as seed_session:
            repository = await _seed_org_registry(
                seed_session,
                role=svc_role,
                origin=origin,
                version="before-replacement",
                action_names=[action_name],
            )
            repository_id = repository.id
            old_version_id = repository.current_version_id
            assert old_version_id is not None

        async with session_factory() as read_session:
            service = RegistryActionsService(read_session, role=svc_role)
            original_load = service._load_action_manifests
            load_calls = 0

            async def replace_version_before_manifest_load(
                rows: Sequence[_ActionMetadataRow],
            ) -> dict[tuple[str, uuid.UUID], RegistryVersionManifest]:
                nonlocal load_calls
                load_calls += 1
                if load_calls == 1:
                    async with session_factory() as write_session:
                        repository = await write_session.scalar(
                            select(RegistryRepository).where(
                                RegistryRepository.id == repository_id
                            )
                        )
                        assert repository is not None
                        repository.current_version_id = None
                        await write_session.flush()
                        await write_session.execute(
                            delete(RegistryVersion).where(
                                RegistryVersion.id == old_version_id
                            )
                        )

                        replacement_manifest = _make_manifest(
                            [action_name], origin=origin
                        )
                        replacement_manifest["actions"][action_name]["description"] = (
                            "Replacement action"
                        )
                        replacement = RegistryVersion(
                            organization_id=svc_role.organization_id,
                            repository_id=repository.id,
                            version="after-replacement",
                            manifest=replacement_manifest,
                            tarball_uri="s3://org/after-replacement.tar.gz",
                        )
                        write_session.add(replacement)
                        await write_session.flush()
                        repository.current_version_id = replacement.id
                        write_session.add(
                            RegistryIndex(
                                organization_id=svc_role.organization_id,
                                registry_version_id=replacement.id,
                                namespace="acme.batch",
                                name="replaced",
                                action_type="udf",
                                description="Replacement action",
                                options={"include_in_schema": True},
                            )
                        )
                        await write_session.commit()

                return await original_load(rows)

            with (
                patch.object(
                    service,
                    "has_entitlement",
                    new=AsyncMock(return_value=True),
                ),
                patch.object(
                    service,
                    "_load_action_manifests",
                    new=replace_version_before_manifest_load,
                ),
            ):
                results = await service.get_actions_from_index([action_name])

        assert load_calls == 2
        assert results[action_name].index_entry.description == "Replacement action"
        assert (
            results[action_name].manifest.actions[action_name].description
            == "Replacement action"
        )
    finally:
        if repository_id is not None:
            async with session_factory() as cleanup_session:
                repository = await cleanup_session.scalar(
                    select(RegistryRepository).where(
                        RegistryRepository.id == repository_id
                    )
                )
                if repository is not None:
                    repository.current_version_id = None
                    await cleanup_session.flush()
                    await cleanup_session.delete(repository)
                    await cleanup_session.commit()
        await engine.dispose()


@pytest.mark.anyio
async def test_list_actions_from_index_by_repository_returns_empty_for_custom_repo_without_entitlement(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    custom_origin = "git+ssh://git@github.com/acme/custom-registry.git"
    custom_repo = await _seed_org_registry(
        session,
        role=svc_role,
        origin=custom_origin,
        version="org-1.0",
        action_names=["acme.repo.only_action"],
    )

    service = RegistryActionsService(session, role=svc_role)
    with patch.object(service, "has_entitlement", new=AsyncMock(return_value=False)):
        actions = await service.list_actions_from_index_by_repository(custom_repo.id)

    assert actions == []


@pytest.mark.anyio
async def test_search_actions_from_index_hides_custom_actions_without_entitlement(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    shared_action = "acme.search.shared"
    custom_only_action = "acme.search.custom_only"
    custom_origin = "git+ssh://git@github.com/acme/custom-registry.git"

    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=[shared_action],
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin=custom_origin,
        version="org-1.0",
        action_names=[shared_action, custom_only_action],
    )

    service = RegistryActionsService(session, role=svc_role)
    with patch.object(service, "has_entitlement", new=AsyncMock(return_value=False)):
        entries = await service.search_actions_from_index("acme.search")

    actions_to_origin = {
        f"{entry.namespace}.{entry.name}": origin for entry, origin in entries
    }
    assert actions_to_origin[shared_action] == DEFAULT_REGISTRY_ORIGIN
    assert custom_only_action not in actions_to_origin


@pytest.mark.anyio
async def test_search_actions_from_index_treats_like_wildcards_as_literal_text(
    session: AsyncSession,
) -> None:
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="literal-search-1.0",
        action_names=[
            "tools.literal.search_events",
            "tools.literal.searchXevents",
            "tools.literal.percent",
            "tools.literal.number",
        ],
    )
    await session.execute(
        update(PlatformRegistryIndex)
        .where(PlatformRegistryIndex.name == "percent")
        .values(description="completion 100% done")
    )
    await session.execute(
        update(PlatformRegistryIndex)
        .where(PlatformRegistryIndex.name == "number")
        .values(description="completion 1000 done")
    )
    await session.commit()

    role = Role(
        type="service",
        organization_id=uuid.uuid4(),
        service_id="tracecat-api",
    )
    service = RegistryActionsService(session, role=role)
    underscore_matches = await service.search_actions_from_index("search_events")
    percent_matches = await service.search_actions_from_index("100% done")

    assert {f"{entry.namespace}.{entry.name}" for entry, _ in underscore_matches} == {
        "tools.literal.search_events"
    }
    assert {f"{entry.namespace}.{entry.name}" for entry, _ in percent_matches} == {
        "tools.literal.percent"
    }


@pytest.mark.anyio
async def test_search_actions_ranks_exact_namespace_before_large_related_catalog(
    session: AsyncSession,
) -> None:
    related_actions = [
        f"tools.example_security.event_{index:03d}" for index in range(60)
    ]
    exact_action = "tools.example.search_events"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="ranked-search-1.0",
        action_names=[*related_actions, exact_action],
    )
    service = RegistryActionsService(
        session,
        role=Role(
            type="service",
            organization_id=uuid.uuid4(),
            service_id="tracecat-api",
        ),
    )

    first_page = await service.search_actions_from_index("example", limit=20)
    all_matches = await service.search_actions_from_index("example")

    assert f"{first_page[0][0].namespace}.{first_page[0][0].name}" == exact_action
    assert len(first_page) == 20
    assert len(all_matches) == 61
    assert [f"{entry.namespace}.{entry.name}" for entry, _ in all_matches] == [
        exact_action,
        *related_actions,
    ]


@pytest.mark.anyio
async def test_classify_missing_actions_separates_entitlement_gaps(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=["acme.platform.retired", "acme.platform.gated"],
    )
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-2.0",
        action_names=["acme.platform.gated"],
        options={"required_entitlements": ["agent_addons"]},
    )

    service = RegistryActionsService(session, role=svc_role)
    with patch.object(
        service, "_get_enabled_entitlements", new=AsyncMock(return_value=set())
    ):
        missing = await service.classify_missing_actions(
            [
                "acme.platform.retired",
                "acme.platform.gated",
                "acme.custom.only",
                "malformed",
            ]
        )

    assert missing.platform == frozenset({"acme.platform.retired"})
    assert missing.entitlement_denied == frozenset({"acme.platform.gated"})


@pytest.mark.anyio
async def test_classify_missing_actions_denies_custom_registry_without_entitlement(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@github.com/acme/custom-registry.git",
        version="org-1.0",
        action_names=["acme.custom.only"],
    )

    service = RegistryActionsService(session, role=svc_role)
    with patch.object(service, "has_entitlement", new=AsyncMock(return_value=False)):
        missing = await service.classify_missing_actions(["acme.custom.only"])

    assert missing.platform == frozenset()
    assert missing.entitlement_denied == frozenset({"acme.custom.only"})


@pytest.mark.anyio
async def test_classify_missing_actions_requires_every_current_row_gated(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=["acme.platform.shared"],
        options={"required_entitlements": ["agent_addons"]},
    )
    await _seed_platform_registry(
        session,
        origin="git+ssh://git@github.com/acme/platform-extra.git",
        version="extra-1.0",
        action_names=["acme.platform.shared"],
    )

    service = RegistryActionsService(session, role=svc_role)
    with (
        patch.object(service, "has_entitlement", new=AsyncMock(return_value=True)),
        patch.object(
            service, "_get_enabled_entitlements", new=AsyncMock(return_value=set())
        ),
    ):
        missing = await service.classify_missing_actions(["acme.platform.shared"])

    assert missing.platform == frozenset({"acme.platform.shared"})
    assert missing.entitlement_denied == frozenset()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("custom_enabled", "org_gated", "platform_gated"),
    [
        # A gated org override shadows the ungated platform action.
        (True, True, False),
        # The custom registry is off, so the gated platform row is selected.
        (False, False, True),
    ],
)
async def test_classify_missing_actions_follows_lookup_precedence(
    svc_role: Role,
    session: AsyncSession,
    custom_enabled: bool,
    org_gated: bool,
    platform_gated: bool,
) -> None:
    action = "acme.shared.action"
    gate = {"required_entitlements": ["agent_addons"]}
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=[action],
        options=gate if platform_gated else None,
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@github.com/acme/custom-registry.git",
        version="org-1.0",
        action_names=[action],
    )
    if org_gated:
        await session.execute(update(RegistryIndex).values(options=gate))
        await session.commit()

    service = RegistryActionsService(session, role=svc_role)
    with (
        patch.object(
            service, "has_entitlement", new=AsyncMock(return_value=custom_enabled)
        ),
        patch.object(
            service, "_get_enabled_entitlements", new=AsyncMock(return_value=set())
        ),
    ):
        found = await service.get_actions_from_index([action])
        missing = await service.classify_missing_actions([action])

    assert found == {}
    assert missing.platform == frozenset()
    assert missing.entitlement_denied == frozenset({action})


async def _approval_defaults_both_ways(
    session: AsyncSession,
    role: Role,
    names: list[str],
    *,
    custom_enabled: bool,
) -> tuple[set[str], set[str]]:
    """Registry defaults as compilation sees them, then as preset policy does."""
    with (
        patch.object(
            RegistryActionsService,
            "has_entitlement",
            new=AsyncMock(return_value=custom_enabled),
        ),
        patch.object(
            RegistryActionsService,
            "_get_enabled_entitlements",
            new=AsyncMock(return_value=set()),
        ),
    ):
        compiled = {
            name
            for name, result in (
                await RegistryActionsService(session, role=role).get_actions_from_index(
                    names
                )
            ).items()
            if result.index_entry.options.get("requires_approval") is True
        }
        # Approval options need no manifests.
        with patch.object(
            RegistryActionsService,
            "_load_action_manifests",
            new=AsyncMock(side_effect=AssertionError("manifest loaded")),
        ):
            policy = await PresetToolPolicyService(
                session, role=role
            ).registry_approval_defaults(names)
    return compiled, policy


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("custom_enabled", "org_options", "platform_options", "expected"),
    [
        # The org row takes precedence over the platform row.
        (True, {"requires_approval": True}, {}, {"acme.shared.action"}),
        (True, {}, {"requires_approval": True}, set()),
        # Without the custom registry, the platform row is selected.
        (False, {"requires_approval": True}, {}, set()),
        (False, {}, {"requires_approval": True}, {"acme.shared.action"}),
        # A selected row with a missing entitlement is dropped, with no fallback.
        (
            True,
            {"requires_approval": True, "required_entitlements": ["agent_addons"]},
            {"requires_approval": True},
            set(),
        ),
    ],
)
async def test_policy_approval_defaults_follow_compile_lookup_precedence(
    svc_role: Role,
    session: AsyncSession,
    custom_enabled: bool,
    org_options: dict[str, object],
    platform_options: dict[str, object],
    expected: set[str],
) -> None:
    action = "acme.shared.action"
    await _seed_platform_registry(
        session,
        origin=DEFAULT_REGISTRY_ORIGIN,
        version="platform-1.0",
        action_names=[action],
        options={"include_in_schema": True, **platform_options},
    )
    await _seed_org_registry(
        session,
        role=svc_role,
        origin="git+ssh://git@github.com/acme/custom-registry.git",
        version="org-1.0",
        action_names=[action],
    )
    await session.execute(
        update(RegistryIndex).values(options={"include_in_schema": True, **org_options})
    )
    await session.commit()

    compiled, policy = await _approval_defaults_both_ways(
        session,
        svc_role,
        [action, "acme.shared.missing"],
        custom_enabled=custom_enabled,
    )

    assert compiled == policy == expected


@pytest.mark.anyio
@pytest.mark.parametrize("current_requires_approval", [False, True])
async def test_policy_approval_defaults_follow_compile_version_selection(
    svc_role: Role,
    session: AsyncSession,
    current_requires_approval: bool,
) -> None:
    action = "acme.versioned.action"
    for version, requires_approval in (
        ("platform-1.0", not current_requires_approval),
        ("platform-2.0", current_requires_approval),
    ):
        # Reusing the origin promotes each seeded version to current.
        await _seed_platform_registry(
            session,
            origin=DEFAULT_REGISTRY_ORIGIN,
            version=version,
            action_names=[action],
            options={
                "include_in_schema": False,
                "requires_approval": requires_approval,
            },
        )

    compiled, policy = await _approval_defaults_both_ways(
        session, svc_role, [action], custom_enabled=True
    )

    assert compiled == policy == ({action} if current_requires_approval else set())
