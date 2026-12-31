"""Tests for RegistryLockService.

This test suite validates:
1. Lock resolution uses current_version_id, not newest row wins
2. Platform registries are queried and available to orgs
3. Org registries override platform for the same origin
4. Helpful error when no current_version is set
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import (
    Organization,
    PlatformRegistryRepository,
    PlatformRegistryVersion,
    RegistryRepository,
    RegistryVersion,
)
from tracecat.dsl.enums import PlatformAction
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    EntitlementRequired,
    RegistryError,
    RegistryLockAmbiguousActionError,
    RegistryLockInvalidDataError,
    TracecatValidationError,
)
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.registry.lock import service as lock_service_module
from tracecat.registry.lock.service import RegistryLockService
from tracecat.registry.lock.types import LockIndex
from tracecat.registry.versions.schemas import (
    RegistryVersionManifest,
    registry_manifest_fingerprint,
)

pytestmark = pytest.mark.usefixtures("db")


def _make_manifest(action_names: list[str]) -> dict:
    """Create a test manifest with given action names."""
    actions = {}
    for name in action_names:
        parts = name.rsplit(".", 1)
        namespace = parts[0] if len(parts) > 1 else "test"
        action_name = parts[-1]
        actions[name] = {
            "namespace": namespace,
            "name": action_name,
            "action_type": "udf",
            "description": f"Test action {name}",
            "interface": {"expects": {}, "returns": None},
            "implementation": {
                "type": "udf",
                "url": "test_origin",
                "module": f"test.{namespace}",
                "name": action_name,
            },
        }
    return {"version": "1.0", "actions": actions}


def _make_template_manifest(
    *,
    template_action: str,
    step_action: str,
    include_step_action: bool = False,
) -> dict:
    """Create a manifest with a template action and a single step action."""
    template_namespace, template_name = template_action.rsplit(".", 1)
    actions = {
        template_action: {
            "namespace": template_namespace,
            "name": template_name,
            "action_type": "template",
            "description": f"Template action {template_action}",
            "interface": {"expects": {}, "returns": None},
            "implementation": {
                "type": "template",
                "template_action": {
                    "type": "action",
                    "definition": {
                        "name": template_name,
                        "namespace": template_namespace,
                        "title": "Template action",
                        "display_group": "Testing",
                        "expects": {},
                        "steps": [
                            {
                                "ref": "step1",
                                "action": step_action,
                                "args": {},
                            }
                        ],
                        "returns": "${{ steps.step1.result }}",
                    },
                },
            },
        },
    }

    if include_step_action:
        step_namespace, step_name = step_action.rsplit(".", 1)
        step_module = "tracecat_registry.core.script"
        step_fn = "run_python"
        if step_action == PlatformAction.CHILD_WORKFLOW_EXECUTE:
            step_module = "tracecat_registry.core.workflow"
            step_fn = "execute"
        actions[step_action] = {
            "namespace": step_namespace,
            "name": step_name,
            "action_type": "udf",
            "description": f"Platform action {step_action}",
            "interface": {"expects": {}, "returns": None},
            "implementation": {
                "type": "udf",
                "url": "tracecat_registry",
                "module": step_module,
                "name": step_fn,
            },
        }

    return {
        "version": "1.0",
        "actions": actions,
    }


async def _add_org_version(
    session: AsyncSession,
    role: Role,
    origin: str,
    version: str,
    manifest: dict,
    *,
    current: bool = True,
) -> RegistryVersion:
    """Add an org registry version, creating the repository if needed."""
    repo = await session.scalar(
        select(RegistryRepository).where(
            RegistryRepository.organization_id == role.organization_id,
            RegistryRepository.origin == origin,
        )
    )
    if repo is None:
        repo = RegistryRepository(organization_id=role.organization_id, origin=origin)
        session.add(repo)
        await session.flush()
    registry_version = RegistryVersion(
        organization_id=role.organization_id,
        repository_id=repo.id,
        version=version,
        manifest=manifest,
        tarball_uri=f"s3://org/{version}.tar.gz",
    )
    session.add(registry_version)
    await session.flush()
    if current:
        repo.current_version_id = registry_version.id
        session.add(repo)
    return registry_version


async def _add_platform_version(
    session: AsyncSession,
    origin: str,
    version: str,
    manifest: dict,
) -> PlatformRegistryVersion:
    """Add a current platform registry version, creating the repository if needed."""
    repo = await session.scalar(
        select(PlatformRegistryRepository).where(
            PlatformRegistryRepository.origin == origin,
        )
    )
    if repo is None:
        repo = PlatformRegistryRepository(origin=origin)
        session.add(repo)
        await session.flush()
    platform_version = PlatformRegistryVersion(
        repository_id=repo.id,
        version=version,
        manifest=manifest,
        tarball_uri=f"s3://platform/{version}.tar.gz",
    )
    session.add(platform_version)
    await session.flush()
    repo.current_version_id = platform_version.id
    session.add(repo)
    return platform_version


@pytest.fixture(autouse=True)
def clear_lock_index_caches() -> Iterator[None]:
    """Keep process-wide lock index caches from leaking between tests."""
    lock_service_module._platform_lock_indexes.clear()
    lock_service_module._org_lock_indexes.clear()
    yield
    lock_service_module._platform_lock_indexes.clear()
    lock_service_module._org_lock_indexes.clear()


def _count_lock_index_builds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every manifest parsed into a lock index."""
    builds: list[str] = []
    build = lock_service_module._build_lock_index

    def counting_build(manifest_json: str) -> Any:
        builds.append(manifest_json)
        return build(manifest_json)

    monkeypatch.setattr(lock_service_module, "_build_lock_index", counting_build)
    return builds


def _record_statements(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """Record the SQL of every statement the session executes from now on."""
    statements: list[str] = []
    execute = session.execute

    async def recording_execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        statements.append(str(statement))
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", recording_execute)
    return statements


@pytest.fixture(autouse=True)
async def seed_builtin_platform_registry(session: AsyncSession) -> None:
    """Seed the builtin platform registry unless a test explicitly clears it."""
    # registry_version_with_manifest commits an org-level builtin repository, which
    # would hide the platform versions these tests add. Production has no such rows.
    await session.execute(
        update(RegistryRepository)
        .where(RegistryRepository.origin == DEFAULT_REGISTRY_ORIGIN)
        .values(current_version_id=None)
    )
    platform_repo = await session.scalar(
        select(PlatformRegistryRepository).where(
            PlatformRegistryRepository.origin == DEFAULT_REGISTRY_ORIGIN,
        )
    )
    if platform_repo is None:
        platform_repo = PlatformRegistryRepository(origin=DEFAULT_REGISTRY_ORIGIN)
        session.add(platform_repo)
        await session.flush()

    if platform_repo.current_version_id is None:
        platform_version = PlatformRegistryVersion(
            repository_id=platform_repo.id,
            version="seeded-builtin-1",
            manifest=_make_manifest(["core.transform.reshape"]),
            tarball_uri="s3://platform/seeded-builtin.tar.gz",
        )
        session.add(platform_version)
        await session.flush()
        platform_repo.current_version_id = platform_version.id
        session.add(platform_repo)

    await session.commit()


@pytest.mark.anyio
async def test_resolve_lock_uses_current_version(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Test that lock resolution uses current_version_id, not newest row wins."""
    await _add_org_version(
        session, svc_role, "test_origin", "1.0.0", _make_manifest(["test.action_a"])
    )
    # Version 2 is newer, but not current
    await _add_org_version(
        session,
        svc_role,
        "test_origin",
        "2.0.0",
        _make_manifest(["test.action_b"]),
        current=False,
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    lock = await service.resolve_lock_with_bindings({"test.action_a"})

    # Should use version 1 (the current version), not version 2
    assert lock.origins["test_origin"] == "1.0.0"
    assert "test.action_a" in lock.actions

    # action_b should NOT be found because version 2 is not current
    with pytest.raises(RegistryLockInvalidDataError, match="not found in any registry"):
        await service.resolve_lock_with_bindings({"test.action_b"})


@pytest.mark.anyio
async def test_resolve_lock_queries_platform_registry(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Test that platform registries are available to organizations."""
    platform_version = await _add_platform_version(
        session,
        "platform_registry",
        "1.0.0",
        _make_manifest(["platform.shared_action"]),
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    lock = await service.resolve_lock_with_bindings({"platform.shared_action"})

    assert "platform_registry" in lock.origins
    assert lock.origins["platform_registry"] == "1.0.0"
    assert lock.actions["platform.shared_action"] == "platform_registry"
    assert lock.origin_fingerprints["platform_registry"] == (
        registry_manifest_fingerprint(
            RegistryVersionManifest.model_validate(platform_version.manifest)
        )
    )


CUSTOM_ORIGIN = "git+ssh://git@example.com/acme/custom-registry.git"
OTHER_CUSTOM_ORIGIN = "git+ssh://git@example.com/acme/other-registry.git"


@pytest.mark.anyio
async def test_resolve_lock_keeps_custom_action_when_builtin_adds_same_name(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """A release that adds a builtin action with a custom action's name changes
    nothing for the org that owns the custom one."""
    action_name = "tools.acme.lookup"
    await _add_org_version(
        session, svc_role, CUSTOM_ORIGIN, "1.0.0", _make_manifest([action_name])
    )
    await session.commit()
    service = RegistryLockService(session, role=svc_role)
    before = await service.resolve_lock_with_bindings({action_name})

    await _add_platform_version(
        session, DEFAULT_REGISTRY_ORIGIN, "builtin-2", _make_manifest([action_name])
    )
    await session.commit()
    after = await service.resolve_lock_with_bindings({action_name})

    assert before.actions == after.actions == {action_name: CUSTOM_ORIGIN}
    assert after.origins == {
        CUSTOM_ORIGIN: "1.0.0",
        DEFAULT_REGISTRY_ORIGIN: "builtin-2",
    }


@pytest.mark.anyio
async def test_resolve_lock_custom_action_does_not_affect_another_org(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Another org keeps the builtin action."""
    action_name = "tools.acme.lookup"
    other_org = Organization(
        id=uuid.uuid4(), name="Other org", slug=f"other-{uuid.uuid4().hex[:8]}"
    )
    session.add(other_org)
    await session.flush()
    await _add_org_version(
        session, svc_role, CUSTOM_ORIGIN, "1.0.0", _make_manifest([action_name])
    )
    await _add_platform_version(
        session, DEFAULT_REGISTRY_ORIGIN, "builtin-2", _make_manifest([action_name])
    )
    await session.commit()

    other_role = svc_role.model_copy(update={"organization_id": other_org.id})
    lock = await RegistryLockService(
        session, role=other_role
    ).resolve_lock_with_bindings({action_name})

    assert lock.actions == {action_name: DEFAULT_REGISTRY_ORIGIN}
    assert set(lock.origins) == {DEFAULT_REGISTRY_ORIGIN}


@pytest.mark.anyio
@pytest.mark.parametrize("action_name", ["core.transform.reshape", "ai.agent.ask"])
async def test_resolve_lock_custom_registry_cannot_replace_protected_action(
    svc_role: Role,
    session: AsyncSession,
    action_name: str,
) -> None:
    """The builtin action wins in protected namespaces."""
    manifest = _make_manifest([action_name])
    await _add_org_version(session, svc_role, CUSTOM_ORIGIN, "1.0.0", manifest)
    await _add_platform_version(session, DEFAULT_REGISTRY_ORIGIN, "builtin-2", manifest)
    await session.commit()

    lock = await RegistryLockService(session, role=svc_role).resolve_lock_with_bindings(
        {action_name}
    )

    assert lock.actions == {action_name: DEFAULT_REGISTRY_ORIGIN}
    assert set(lock.origins) == {DEFAULT_REGISTRY_ORIGIN}


@pytest.mark.anyio
async def test_resolve_lock_raises_ambiguous_error_for_two_custom_registries(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Two custom registries with the same action name are a typed collision."""
    action_name = "tools.acme.lookup"
    manifest = _make_manifest([action_name])
    await _add_org_version(session, svc_role, CUSTOM_ORIGIN, "1.0.0", manifest)
    await _add_org_version(session, svc_role, OTHER_CUSTOM_ORIGIN, "1.0.0", manifest)
    await _add_platform_version(session, DEFAULT_REGISTRY_ORIGIN, "builtin-2", manifest)
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    with pytest.raises(RegistryLockAmbiguousActionError) as exc_info:
        await service.resolve_lock_with_bindings({action_name})

    assert exc_info.value.action_name == action_name
    assert set(exc_info.value.origins) == {CUSTOM_ORIGIN, OTHER_CUSTOM_ORIGIN}
    assert "defined in multiple registries" in str(exc_info.value)
    assert isinstance(exc_info.value, RegistryLockInvalidDataError)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("used", "expected_origin"),
    [
        pytest.param(
            {"tools.acme.report"}, DEFAULT_REGISTRY_ORIGIN, id="builtin_template"
        ),
        pytest.param({"tools.custom.report"}, CUSTOM_ORIGIN, id="custom_template"),
        pytest.param(
            {"tools.acme.report", "tools.acme.lookup"},
            CUSTOM_ORIGIN,
            id="direct_and_builtin_template",
        ),
        pytest.param(
            {"tools.acme.report", "tools.custom.report"},
            CUSTOM_ORIGIN,
            id="both_templates",
        ),
    ],
)
async def test_resolve_lock_template_steps_with_replaced_action(
    svc_role: Role,
    session: AsyncSession,
    used: set[str],
    expected_origin: str,
) -> None:
    """Only a builtin template's step stays builtin; any other use binds custom."""
    step = "tools.acme.lookup"
    await _add_platform_version(
        session,
        DEFAULT_REGISTRY_ORIGIN,
        "builtin-2",
        _make_template_manifest(
            template_action="tools.acme.report",
            step_action=step,
            include_step_action=True,
        ),
    )
    await _add_org_version(
        session,
        svc_role,
        CUSTOM_ORIGIN,
        "1.0.0",
        _make_template_manifest(
            template_action="tools.custom.report",
            step_action=step,
            include_step_action=True,
        ),
    )
    await session.commit()

    lock = await RegistryLockService(session, role=svc_role).resolve_lock_with_bindings(
        used
    )

    assert set(lock.actions) == used | {step}
    assert lock.actions[step] == expected_origin


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("custom_registry_enabled", "expected_version"),
    [
        pytest.param(True, "org-2.0", id="org_overrides_platform"),
        pytest.param(False, "platform-1.0", id="platform_when_custom_disabled"),
    ],
)
async def test_resolve_lock_shared_origin_precedence(
    svc_role: Role,
    session: AsyncSession,
    custom_registry_enabled: bool,
    expected_version: str,
) -> None:
    """Org registries override platform for the same origin unless custom
    registries are disabled."""
    origin = "shared_origin"
    action_name = "shared.action"
    await _add_platform_version(
        session, origin, "platform-1.0", _make_manifest([action_name])
    )
    await _add_org_version(
        session, svc_role, origin, "org-2.0", _make_manifest([action_name])
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    if not custom_registry_enabled:
        service.has_entitlement = AsyncMock(return_value=False)

    lock = await service.resolve_lock_with_bindings({action_name})

    assert lock.origins[origin] == expected_version
    assert lock.actions[action_name] == origin


@pytest.mark.anyio
async def test_resolve_lock_requires_entitlement_for_custom_only_action(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Custom-only actions should require custom registry entitlement."""
    await _add_org_version(
        session,
        svc_role,
        "git+ssh://git@github.com/acme/custom.git",
        "1.0.0",
        _make_manifest(["tools.custom.only_action"]),
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    service.has_entitlement = AsyncMock(return_value=False)

    with pytest.raises(EntitlementRequired, match="custom_registry") as exc_info:
        await service.resolve_lock_with_bindings({"tools.custom.only_action"})

    assert exc_info.value.detail is not None
    assert exc_info.value.detail["entitlement"] == "custom_registry"
    assert exc_info.value.detail["unavailable_actions"] == ["tools.custom.only_action"]
    assert "tools.custom.only_action" in str(exc_info.value)
    assert "\n\nUnavailable actions on your current plan:\n-" in str(exc_info.value)
    assert "git+ssh://git@github.com/acme/custom.git" not in str(exc_info.value)


@pytest.mark.anyio
async def test_resolve_lock_fails_without_current_version(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Test that lock resolution fails with helpful error when no current_version is set."""
    await _add_org_version(
        session,
        svc_role,
        "test_origin",
        "1.0.0",
        _make_manifest(["test.action"]),
        current=False,
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    with pytest.raises(RegistryLockInvalidDataError, match="not found in any registry"):
        await service.resolve_lock_with_bindings({"test.action"})


@pytest.mark.anyio
async def test_resolve_lock_combines_platform_and_org(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Test that lock can contain actions from both platform and org registries."""
    await _add_platform_version(
        session, "platform_origin", "1.0.0", _make_manifest(["platform.action"])
    )
    await _add_org_version(
        session, svc_role, "org_origin", "2.0.0", _make_manifest(["org.action"])
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    lock = await service.resolve_lock_with_bindings({"platform.action", "org.action"})

    assert "platform_origin" in lock.origins
    assert "org_origin" in lock.origins
    assert lock.actions["platform.action"] == "platform_origin"
    assert lock.actions["org.action"] == "org_origin"


@pytest.mark.anyio
async def test_resolve_lock_allows_template_step_with_run_python(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Template steps should allow core.script.run_python platform action."""
    template_action = "tools.testing.template_with_python"
    platform_action = PlatformAction.RUN_PYTHON

    # Use org-scoped origin override to avoid ambiguity with the built-in
    # `tracecat_registry` definition of `core.script.run_python`.
    await _add_org_version(
        session,
        svc_role,
        "tracecat_registry",
        "1.0.0",
        _make_template_manifest(
            template_action=template_action,
            step_action=platform_action,
            include_step_action=True,
        ),
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    lock = await service.resolve_lock_with_bindings({template_action})

    assert template_action in lock.actions
    assert platform_action in lock.actions


@pytest.mark.anyio
async def test_resolve_lock_always_includes_builtin_registry(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Builtin tracecat_registry must be in the lock as a runtime dependency.

    Custom actions import decorators/secrets/context from tracecat_registry,
    so the ephemeral nsjail sandbox must always mount the builtin tarball —
    even when no workflow action directly resolves to it.
    """
    await _add_platform_version(
        session,
        "tracecat_registry",
        "1.0.0-beta.39",
        _make_manifest(["core.transform"]),
    )
    # Org registry with a custom action that the workflow uses
    await _add_org_version(
        session,
        svc_role,
        "git+ssh://git@github.com/acme/internal.git",
        "abc123",
        _make_manifest(["integrations.greetings.say_hello"]),
    )
    await session.commit()

    # Workflow uses only the custom action — does NOT map to tracecat_registry
    service = RegistryLockService(session, role=svc_role)
    lock = await service.resolve_lock_with_bindings(
        {"integrations.greetings.say_hello"}
    )

    # Custom origin is present because its action is used
    assert "git+ssh://git@github.com/acme/internal.git" in lock.origins
    assert lock.actions["integrations.greetings.say_hello"] == (
        "git+ssh://git@github.com/acme/internal.git"
    )

    # Builtin registry is present as a runtime dependency, even though no
    # workflow action resolves to it.
    assert "tracecat_registry" in lock.origins
    assert lock.origins["tracecat_registry"] == "1.0.0-beta.39"
    # But no action is bound to it
    assert "tracecat_registry" not in lock.actions.values()


@pytest.mark.anyio
async def test_resolve_lock_overwrites_builtin_origin_with_platform_version(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Builtin lock origin should always resolve to the platform selected version."""
    platform_version = await _add_platform_version(
        session, "tracecat_registry", "2.0.0-beta.1", _make_manifest(["core.transform"])
    )
    await _add_org_version(
        session,
        svc_role,
        "tracecat_registry",
        "org-override-1",
        _make_manifest(["tools.custom.same_origin"]),
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    lock = await service.resolve_lock_with_bindings({"tools.custom.same_origin"})

    assert lock.actions["tools.custom.same_origin"] == "tracecat_registry"
    assert lock.origins["tracecat_registry"] == "2.0.0-beta.1"
    assert lock.origin_fingerprints[
        "tracecat_registry"
    ] == registry_manifest_fingerprint(
        RegistryVersionManifest.model_validate(platform_version.manifest)
    )


@pytest.mark.anyio
async def test_resolve_lock_raises_when_platform_builtin_not_synced(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Unsynced builtin registry should block lock freezing until sync completes."""

    # Simulate an unsynced platform by clearing any seeded builtin version.
    seeded_platform_repo = await session.scalar(
        select(PlatformRegistryRepository).where(
            PlatformRegistryRepository.origin == "tracecat_registry",
        )
    )
    if seeded_platform_repo is not None:
        seeded_platform_repo.current_version_id = None
        session.add(seeded_platform_repo)
        await session.flush()

    await _add_org_version(
        session,
        svc_role,
        "git+ssh://git@github.com/acme/internal.git",
        "abc123",
        _make_manifest(["integrations.greetings.say_hello"]),
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    with pytest.raises(BuiltinRegistryHasNoSelectionError, match="retry shortly"):
        await service.resolve_lock_with_bindings({"integrations.greetings.say_hello"})


@pytest.mark.anyio
async def test_resolve_lock_rejects_template_step_with_other_platform_action(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Template steps should still reject unsupported platform actions."""
    template_action = "tools.testing.template_with_subflow"
    platform_action = PlatformAction.CHILD_WORKFLOW_EXECUTE

    await _add_platform_version(
        session,
        "platform_registry",
        "1.0.0",
        _make_template_manifest(
            template_action=template_action,
            step_action=platform_action,
        ),
    )
    await session.commit()

    service = RegistryLockService(session, role=svc_role)
    with pytest.raises(
        RegistryLockInvalidDataError,
        match="Platform actions cannot be used inside templates",
    ):
        await service.resolve_lock_with_bindings({template_action})


@pytest.mark.anyio
async def test_resolve_lock_cache_hit_skips_manifest_query(
    svc_role: Role,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warm cache resolves without reading or parsing any manifest."""
    await _add_org_version(
        session, svc_role, "org_origin", "1.0.0", _make_manifest(["org.action"])
    )
    await session.commit()
    builds = _count_lock_index_builds(monkeypatch)
    service = RegistryLockService(session, role=svc_role)
    service.has_entitlement = AsyncMock(return_value=True)
    first = await service.resolve_lock_with_bindings({"org.action"})
    # Other tests may leave current versions behind, so count rather than assume.
    cold_builds = len(builds)
    assert cold_builds >= 2  # at least builtin platform + org

    statements = _record_statements(session, monkeypatch)
    second = await service.resolve_lock_with_bindings({"org.action"})

    assert second == first
    assert len(builds) == cold_builds
    # One round trip for the current platform and org version rows.
    assert len(statements) == 1
    assert "manifest" not in statements[0]


@pytest.mark.anyio
async def test_org_without_registries_skips_entitlement_check(
    svc_role: Role,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no org registry rows there is nothing to gate, so no entitlement call."""
    # A fresh org: shared fixtures may seed registries for the test org.
    role = svc_role.model_copy(update={"organization_id": uuid.uuid4()})
    service = RegistryLockService(session, role=role)
    has_entitlement = AsyncMock(return_value=False)
    service.has_entitlement = has_entitlement
    await service.resolve_lock_with_bindings({"core.transform.reshape"})

    statements = _record_statements(session, monkeypatch)
    lock = await service.resolve_lock_with_bindings({"core.transform.reshape"})

    assert lock.actions["core.transform.reshape"] == DEFAULT_REGISTRY_ORIGIN
    has_entitlement.assert_not_awaited()
    assert len(statements) == 1


@pytest.mark.anyio
async def test_resolve_lock_new_version_id_misses_cache(
    svc_role: Role,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Promoting a new version row loads its manifest instead of reusing the old one."""
    await _add_platform_version(
        session, "platform_registry", "1.0.0", _make_manifest(["platform.old"])
    )
    await session.commit()
    builds = _count_lock_index_builds(monkeypatch)
    service = RegistryLockService(session, role=svc_role)
    await service.resolve_lock_with_bindings({"platform.old"})
    builds_before = len(builds)

    new_version = await _add_platform_version(
        session, "platform_registry", "2.0.0", _make_manifest(["platform.new"])
    )
    await session.commit()
    lock = await service.resolve_lock_with_bindings({"platform.new"})

    assert len(builds) == builds_before + 1
    assert lock.origins["platform_registry"] == "2.0.0"
    assert lock.origin_fingerprints["platform_registry"] == (
        registry_manifest_fingerprint(
            RegistryVersionManifest.model_validate(new_version.manifest)
        )
    )
    with pytest.raises(RegistryLockInvalidDataError, match="not found"):
        await service.resolve_lock_with_bindings({"platform.old"})


@pytest.mark.anyio
async def test_org_lock_index_is_never_served_to_another_org(
    svc_role: Role,
    session: AsyncSession,
) -> None:
    """Org A's cached index stays keyed to org A, even for the same version ID."""
    org_a_version = await _add_org_version(
        session, svc_role, "org_origin", "1.0.0", _make_manifest(["org.action"])
    )
    await session.commit()
    org_a_service = RegistryLockService(session, role=svc_role)
    await org_a_service.resolve_lock_with_bindings({"org.action"})
    assert (
        lock_service_module._org_lock_indexes.get(
            (org_a_service.organization_id, org_a_version.id)
        )
        is not None
    )

    org_b_role = svc_role.model_copy(update={"organization_id": uuid.uuid4()})
    org_b_service = RegistryLockService(session, role=org_b_role)
    # A miss for org B goes to the database, scoped to org B, and finds nothing.
    with pytest.raises(RegistryError, match="no longer exists"):
        await org_b_service._get_org_lock_index(org_a_version.id)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("break_action", "expected_error"),
    [
        pytest.param(
            lambda action: action.update(implementation={"type": "unknown"}),
            ValidationError,
            id="schema-invalid",
        ),
        pytest.param(
            lambda action: action.update(
                implementation={"type": "udf", "url": 1, "module": "m", "name": "n"}
            ),
            ValidationError,
            id="malformed-udf",
        ),
        pytest.param(
            lambda action: action["implementation"]["template_action"][
                "definition"
            ].update(steps=[]),
            TracecatValidationError,
            id="template-without-steps",
        ),
    ],
)
async def test_invalid_implementation_only_fails_locks_that_use_it(
    svc_role: Role,
    session: AsyncSession,
    break_action: Callable[[dict[str, Any]], None],
    expected_error: type[Exception],
) -> None:
    """An unusable action doesn't break lock resolution for the rest of its registry."""
    manifest = _make_template_manifest(
        template_action="org.broken", step_action="org.good"
    )
    manifest["actions"].update(_make_manifest(["org.good"])["actions"])
    break_action(manifest["actions"]["org.broken"])
    await _add_org_version(session, svc_role, "org_origin", "1.0.0", manifest)
    await session.commit()
    service = RegistryLockService(session, role=svc_role)

    lock = await service.resolve_lock_with_bindings({"org.good"})
    assert lock.actions["org.good"] == "org_origin"

    with pytest.raises(expected_error):
        await service.resolve_lock_with_bindings({"org.broken"})


@pytest.mark.anyio
@pytest.mark.parametrize("custom_registry_enabled", [True, False])
async def test_unfingerprintable_org_manifest_only_fails_locks_that_include_it(
    svc_role: Role,
    session: AsyncSession,
    custom_registry_enabled: bool,
) -> None:
    """A manifest with a 128-bit default only fails locks it takes part in.

    JSONB keeps the integer, but the fingerprint can't encode it. An org
    registry excluded by the entitlement is never fingerprinted.
    """
    manifest = _make_manifest(["org.bigint"])
    manifest["actions"]["org.bigint"]["interface"]["expects"] = {
        "type": "object",
        "properties": {"limit": {"type": "integer", "default": 2**128 - 1}},
    }
    await _add_org_version(session, svc_role, "org_origin", "1.0.0", manifest)
    await session.commit()
    service = RegistryLockService(session, role=svc_role)
    service.has_entitlement = AsyncMock(return_value=custom_registry_enabled)

    if custom_registry_enabled:
        with pytest.raises(TypeError, match="64-bit"):
            await service.resolve_lock_with_bindings({"core.transform.reshape"})
    else:
        lock = await service.resolve_lock_with_bindings({"core.transform.reshape"})
        assert lock.actions["core.transform.reshape"] == DEFAULT_REGISTRY_ORIGIN


@pytest.mark.anyio
async def test_resolve_lock_retries_when_a_version_is_replaced(
    svc_role: Role,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version deleted between reading its ID and its manifest re-reads the IDs."""
    old_version = await _add_platform_version(
        session, "platform_registry", "1.0.0", _make_manifest(["platform.old"])
    )
    await session.commit()
    service = RegistryLockService(session, role=svc_role)
    get_index = service._get_platform_lock_index
    replaced = False

    async def replace_then_get(version_id: uuid.UUID) -> LockIndex:
        nonlocal replaced
        if version_id == old_version.id and not replaced:
            # The IDs are read; promote a new version and delete the old row
            # before its manifest is fetched.
            replaced = True
            await _add_platform_version(
                session, "platform_registry", "2.0.0", _make_manifest(["platform.new"])
            )
            await session.delete(old_version)
            await session.commit()
        return await get_index(version_id)

    monkeypatch.setattr(service, "_get_platform_lock_index", replace_then_get)
    lock = await service.resolve_lock_with_bindings({"platform.new"})

    assert replaced
    assert lock.origins["platform_registry"] == "2.0.0"
    assert lock.actions["platform.new"] == "platform_registry"


@pytest.mark.anyio
async def test_concurrent_cold_callers_fetch_and_build_once(
    svc_role: Role,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callers that miss on the same version together read its manifest once."""
    version = await _add_platform_version(
        session, "platform_registry", "1.0.0", _make_manifest(["platform.action"])
    )
    await session.commit()
    builds = _count_lock_index_builds(monkeypatch)
    statements = _record_statements(session, monkeypatch)
    services = [RegistryLockService(session, role=svc_role) for _ in range(8)]

    indexes = await asyncio.gather(
        *(service._get_platform_lock_index(version.id) for service in services)
    )

    assert len(builds) == 1
    assert len([sql for sql in statements if "manifest" in sql]) == 1
    assert all(index is indexes[0] for index in indexes)
    assert not lock_service_module._index_key_locks


@pytest.mark.anyio
async def test_cancelled_cold_caller_does_not_start_a_second_build(
    svc_role: Role,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later caller joins the build a cancelled caller started."""
    version = await _add_platform_version(
        session, "platform_registry", "1.0.0", _make_manifest(["platform.action"])
    )
    await session.commit()
    started = threading.Event()
    release = threading.Event()
    builds: list[str] = []
    build = lock_service_module._build_lock_index

    def blocking_build(manifest_json: str) -> Any:
        builds.append(manifest_json)
        started.set()
        assert release.wait(5)
        return build(manifest_json)

    monkeypatch.setattr(lock_service_module, "_build_lock_index", blocking_build)
    statements = _record_statements(session, monkeypatch)

    first = asyncio.create_task(
        RegistryLockService(session, role=svc_role)._get_platform_lock_index(version.id)
    )
    assert await asyncio.to_thread(started.wait, 5)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(
        RegistryLockService(session, role=svc_role)._get_platform_lock_index(version.id)
    )
    await asyncio.sleep(0)
    release.set()
    index = await second

    assert len(builds) == 1
    assert len([sql for sql in statements if "manifest" in sql]) == 1
    assert "platform.action" in index.action_names
    assert not lock_service_module._index_key_locks
