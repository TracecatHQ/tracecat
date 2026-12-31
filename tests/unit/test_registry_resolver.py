"""Unit tests for registry resolver module."""

import asyncio
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from tracecat_registry._internal.models import RegistrySecret

from tracecat.auth.types import Role
from tracecat.dsl.common import create_default_execution_context
from tracecat.dsl.schemas import ActionStatement, RunActionInput, RunContext
from tracecat.exceptions import (
    EntitlementRequired,
    RegistryError,
    RegistryValidationError,
)
from tracecat.executor import registry_resolver
from tracecat.executor import service as executor_service
from tracecat.executor.schemas import (
    ActionImplementation,
    ExecutorResultSuccess,
    ResolvedContext,
)
from tracecat.expressions.expectations import create_expectation_model
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.actions.schemas import TemplateActionDefinition
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.versions.schemas import (
    RegistryVersionManifest,
    RegistryVersionManifestAction,
)


@pytest.fixture(autouse=True)
async def clear_resolver_cache():
    """Clear resolver cache before each test."""
    await registry_resolver.clear_cache()
    yield
    await registry_resolver.clear_cache()


def _make_manifest(
    actions: dict[str, dict],
) -> RegistryVersionManifest:
    """Create a test manifest with the given actions."""
    manifest_actions = {}
    for action_name, impl in actions.items():
        namespace, name = action_name.rsplit(".", 1)
        manifest_actions[action_name] = RegistryVersionManifestAction(
            namespace=namespace,
            name=name,
            action_type="udf" if impl.get("type") == "udf" else "template",
            description=f"Test action {action_name}",
            interface={"expects": {}, "returns": {}},
            implementation=impl,
        )
    return RegistryVersionManifest(actions=manifest_actions)


class TestBuildActionImpl:
    """Tests for lazy per-action _build_action_impl function."""

    def test_build_udf_impl(self):
        """Test building impl for a UDF action."""
        manifest = _make_manifest(
            {
                "core.transform.reshape": {
                    "type": "udf",
                    "url": "tracecat_registry",
                    "module": "tracecat_registry.integrations.core.transform",
                    "name": "reshape",
                }
            }
        )

        impl = registry_resolver._build_action_impl(
            "core.transform.reshape",
            manifest.actions["core.transform.reshape"],
            "tracecat_registry",
        )

        assert impl.type == "udf"
        assert impl.module == "tracecat_registry.integrations.core.transform"
        assert impl.name == "reshape"
        assert impl.origin == "tracecat_registry"

    def test_build_template_impl(self):
        """Test building impl for a template action."""
        manifest = _make_manifest(
            {
                "tools.zendesk.get_ticket": {
                    "type": "template",
                    "template_action": {
                        "definition": {
                            "name": "get_ticket",
                            "namespace": "tools.zendesk",
                            "title": "Get Zendesk Ticket",
                            "description": "Get a ticket",
                            "display_group": "Zendesk",
                            "expects": {},
                            "steps": [
                                {
                                    "ref": "get_ticket",
                                    "action": "core.http_request",
                                    "args": {"url": "https://api.zendesk.com"},
                                }
                            ],
                            "returns": "${{ steps.get_ticket.result }}",
                        }
                    },
                }
            }
        )

        impl = registry_resolver._build_action_impl(
            "tools.zendesk.get_ticket",
            manifest.actions["tools.zendesk.get_ticket"],
            "custom_registry",
        )

        assert impl.type == "template"
        assert impl.template_definition is not None
        assert impl.origin == "custom_registry"


class TestManifestCache:
    """Tests for cache scoping, two-tier version-ID lookup, coalescing, and retries."""

    @pytest.mark.anyio
    async def test_platform_manifest_is_shared_across_organizations(self):
        version_id = uuid.uuid4()
        entry = registry_resolver.ManifestCacheEntry(manifest=_make_manifest({}))

        with (
            patch.object(
                registry_resolver,
                "_resolve_version_id",
                new_callable=AsyncMock,
                return_value=version_id,
            ) as mock_resolve_id,
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                new_callable=AsyncMock,
                return_value=entry,
            ) as mock_load,
        ):
            first = await registry_resolver._get_manifest_entry(
                "tracecat_registry", "v1", uuid.uuid4()
            )
            second = await registry_resolver._get_manifest_entry(
                "tracecat_registry", "v1", uuid.uuid4()
            )

        assert first is second
        mock_resolve_id.assert_awaited_once_with("tracecat_registry", "v1", None)
        mock_load.assert_awaited_once_with(version_id, None)

    @pytest.mark.anyio
    async def test_org_manifest_remains_scoped_to_organization(self):
        version_a = uuid.uuid4()
        version_b = uuid.uuid4()
        entry = registry_resolver.ManifestCacheEntry(manifest=_make_manifest({}))
        first_org = uuid.uuid4()
        second_org = uuid.uuid4()

        with (
            patch.object(
                registry_resolver,
                "_resolve_version_id",
                new_callable=AsyncMock,
                side_effect=[version_a, version_b],
            ) as mock_resolve_id,
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                new_callable=AsyncMock,
                return_value=entry,
            ) as mock_load,
        ):
            await registry_resolver._get_manifest_entry(
                "custom_registry", "v1", first_org
            )
            await registry_resolver._get_manifest_entry(
                "custom_registry", "v1", second_org
            )

        assert mock_resolve_id.await_count == 2
        mock_resolve_id.assert_any_await("custom_registry", "v1", first_org)
        mock_resolve_id.assert_any_await("custom_registry", "v1", second_org)
        assert mock_load.await_count == 2
        mock_load.assert_any_await(version_a, first_org)
        mock_load.assert_any_await(version_b, second_org)

    @pytest.mark.anyio
    async def test_expired_version_id_rechecks_id_but_reuses_manifest(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        version_id = uuid.uuid4()
        entry = registry_resolver.ManifestCacheEntry(manifest=_make_manifest({}))
        version_ids = registry_resolver._VersionIdCache[tuple[str, str]](
            maxsize=4, ttl=0
        )
        monkeypatch.setattr(registry_resolver, "_platform_version_ids", version_ids)

        with (
            patch.object(
                registry_resolver,
                "_resolve_version_id",
                new_callable=AsyncMock,
                return_value=version_id,
            ) as mock_resolve_id,
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                new_callable=AsyncMock,
                return_value=entry,
            ) as mock_load,
        ):
            await registry_resolver._get_manifest_entry(
                "tracecat_registry", "1.0.0", uuid.uuid4()
            )
            # The ID is already expired (ttl=0): this read re-checks it in the
            # background and the manifest-by-row-ID cache, which has no TTL, hits.
            await registry_resolver._get_manifest_entry(
                "tracecat_registry", "1.0.0", uuid.uuid4()
            )
            await asyncio.gather(*version_ids._lookups.values())

        assert mock_resolve_id.await_count == 2
        mock_load.assert_awaited_once_with(version_id, None)

    @pytest.mark.anyio
    async def test_expired_version_id_does_not_block_callers_on_refresh(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """After the TTL, callers get the cached ID while one lookup refreshes it."""
        version_id = uuid.uuid4()
        entry = registry_resolver.ManifestCacheEntry(manifest=_make_manifest({}))
        version_ids = registry_resolver._VersionIdCache[tuple[str, str]](
            maxsize=4, ttl=0
        )
        monkeypatch.setattr(registry_resolver, "_platform_version_ids", version_ids)
        release_refresh = asyncio.Event()
        lookups = 0

        async def resolve_version_id(*_args: object) -> uuid.UUID:
            nonlocal lookups
            lookups += 1
            if lookups > 1:
                await release_refresh.wait()
            return version_id

        with (
            patch.object(
                registry_resolver,
                "_resolve_version_id",
                side_effect=resolve_version_id,
            ),
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                new_callable=AsyncMock,
                return_value=entry,
            ),
        ):
            await registry_resolver._get_manifest_entry(
                "tracecat_registry", "1.0.0", uuid.uuid4()
            )
            # Without stale reads, all 20 callers would wait on the blocked lookup.
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        registry_resolver._get_manifest_entry(
                            "tracecat_registry", "1.0.0", uuid.uuid4()
                        )
                        for _ in range(20)
                    )
                ),
                timeout=1,
            )
            assert all(result is entry for result in results)
            assert lookups == 2

            release_refresh.set()
            await asyncio.gather(*version_ids._lookups.values())

        assert lookups == 2

    @pytest.mark.anyio
    async def test_failed_version_id_refresh_drops_entry(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A failed refresh is not cached away: the next caller sees the error."""
        version_id = uuid.uuid4()
        entry = registry_resolver.ManifestCacheEntry(manifest=_make_manifest({}))
        version_ids = registry_resolver._VersionIdCache[tuple[str, str]](
            maxsize=4, ttl=0
        )
        monkeypatch.setattr(registry_resolver, "_platform_version_ids", version_ids)
        missing = RegistryError("Platform registry version not found")

        with (
            patch.object(
                registry_resolver,
                "_resolve_version_id",
                new_callable=AsyncMock,
                side_effect=[version_id, missing, missing],
            ),
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                new_callable=AsyncMock,
                return_value=entry,
            ),
            patch.object(registry_resolver, "logger") as mock_logger,
        ):
            await registry_resolver._get_manifest_entry(
                "tracecat_registry", "1.0.0", uuid.uuid4()
            )
            # Stale read starts the refresh that fails.
            await registry_resolver._get_manifest_entry(
                "tracecat_registry", "1.0.0", uuid.uuid4()
            )
            await asyncio.gather(*version_ids._lookups.values(), return_exceptions=True)
            # Nothing awaited the background refresh, so it is logged.
            mock_logger.warning.assert_called_once()

            with pytest.raises(RegistryError, match="version not found"):
                await registry_resolver._get_manifest_entry(
                    "tracecat_registry", "1.0.0", uuid.uuid4()
                )

    @pytest.mark.anyio
    async def test_version_id_cache_is_bounded(self):
        version_ids = registry_resolver._VersionIdCache[str](maxsize=2, ttl=60)
        ids = {key: uuid.uuid4() for key in ("a", "b", "c")}

        for key, version_id in ids.items():

            async def lookup(value: uuid.UUID = version_id) -> uuid.UUID:
                return value

            assert await version_ids.get(key, lookup) == version_id

        assert list(version_ids._entries) == ["b", "c"]

    @pytest.mark.anyio
    async def test_concurrent_orgs_resolve_action_same_origin_version_get_own_manifests(
        self,
    ):
        """Two orgs calling resolve_action concurrently for the same origin/version get isolated impls."""
        org_a = uuid.uuid4()
        org_b = uuid.uuid4()
        vid_a = uuid.uuid4()
        vid_b = uuid.uuid4()
        custom_origin = "git+ssh://git@github.com/shared/custom.git"
        action_name = "acme.custom.run"

        entry_a = registry_resolver.ManifestCacheEntry(
            manifest=_make_manifest(
                {
                    action_name: {
                        "type": "udf",
                        "url": custom_origin,
                        "module": "tenant_a.mod",
                        "name": "run_a",
                    }
                }
            )
        )
        entry_b = registry_resolver.ManifestCacheEntry(
            manifest=_make_manifest(
                {
                    action_name: {
                        "type": "udf",
                        "url": custom_origin,
                        "module": "tenant_b.mod",
                        "name": "run_b",
                    }
                }
            )
        )

        barrier = asyncio.Event()
        arrived = 0

        async def resolve_id_for_org(
            _origin: str, _version: str, organization_id: uuid.UUID | None
        ) -> uuid.UUID:
            return vid_a if organization_id == org_a else vid_b

        async def load_for_org(
            _version_id: uuid.UUID, organization_id: uuid.UUID | None
        ) -> registry_resolver.ManifestCacheEntry:
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                barrier.set()
            await barrier.wait()
            return entry_a if organization_id == org_a else entry_b

        lock = RegistryLock(
            origins={custom_origin: "v1"},
            actions={action_name: custom_origin},
        )

        with (
            patch.object(
                registry_resolver,
                "_resolve_version_id",
                new_callable=AsyncMock,
                side_effect=resolve_id_for_org,
            ),
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                new_callable=AsyncMock,
                side_effect=load_for_org,
            ) as mock_load,
        ):
            async with asyncio.timeout(5):
                impl_a, impl_b = await asyncio.gather(
                    registry_resolver.resolve_action(action_name, lock, org_a),
                    registry_resolver.resolve_action(action_name, lock, org_b),
                )
                impl_a_cached, impl_b_cached = await asyncio.gather(
                    registry_resolver.resolve_action(action_name, lock, org_a),
                    registry_resolver.resolve_action(action_name, lock, org_b),
                )

        assert impl_a.module == "tenant_a.mod"
        assert impl_a.name == "run_a"
        assert impl_a_cached is impl_a
        assert impl_b.module == "tenant_b.mod"
        assert impl_b.name == "run_b"
        assert impl_b_cached is impl_b
        assert mock_load.await_count == 2

    @pytest.mark.anyio
    async def test_concurrent_platform_misses_are_coalesced(self):
        version_id = uuid.uuid4()
        entry = registry_resolver.ManifestCacheEntry(manifest=_make_manifest({}))
        load_started = asyncio.Event()
        release_load = asyncio.Event()
        load_count = 0

        async def load_once(*_args: object) -> registry_resolver.ManifestCacheEntry:
            nonlocal load_count
            load_count += 1
            load_started.set()
            await release_load.wait()
            return entry

        organization_ids = [uuid.uuid4() for _ in range(20)]
        with (
            patch.object(
                registry_resolver,
                "_resolve_version_id",
                new_callable=AsyncMock,
                return_value=version_id,
            ),
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                side_effect=load_once,
            ),
        ):
            tasks = [
                asyncio.create_task(
                    registry_resolver._get_manifest_entry(
                        "tracecat_registry", "v1", organization_id
                    )
                )
                for organization_id in organization_ids
            ]
            await load_started.wait()
            release_load.set()
            results = await asyncio.gather(*tasks)

        assert load_count == 1
        assert all(result is entry for result in results)

    @pytest.mark.anyio
    async def test_failed_manifest_load_can_retry(self):
        version_id = uuid.uuid4()
        entry = registry_resolver.ManifestCacheEntry(manifest=_make_manifest({}))

        with (
            patch.object(
                registry_resolver,
                "_resolve_version_id",
                new_callable=AsyncMock,
                return_value=version_id,
            ),
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                new_callable=AsyncMock,
                side_effect=[RegistryError("temporary failure"), entry],
            ) as mock_load,
        ):
            with pytest.raises(RegistryError, match="temporary failure"):
                await registry_resolver._get_manifest_entry(
                    "tracecat_registry", "v1", uuid.uuid4()
                )
            result = await registry_resolver._get_manifest_entry(
                "tracecat_registry", "v1", uuid.uuid4()
            )

        assert result is entry
        assert mock_load.await_count == 2

    @pytest.mark.anyio
    async def test_load_manifest_entry_closes_session_before_off_loop_parse(self):
        manifest = _make_manifest(
            {
                "core.transform.reshape": {
                    "type": "udf",
                    "url": "tracecat_registry",
                    "module": "tracecat_registry.integrations.core.transform",
                    "name": "reshape",
                }
            }
        )
        raw_json = manifest.model_dump_json()
        events: list[str] = []

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = raw_json
        mock_session = AsyncMock()
        mock_session.execute.return_value = mock_result

        class _TrackingCM:
            async def __aenter__(self) -> AsyncMock:
                events.append("session_enter")
                return mock_session

            async def __aexit__(self, *_args: object) -> bool:
                events.append("session_exit")
                return False

        real_to_thread = asyncio.to_thread

        async def tracking_to_thread(fn, *args, **kwargs):
            events.append("to_thread")
            return await real_to_thread(fn, *args, **kwargs)

        with (
            patch.object(
                registry_resolver,
                "get_async_session_context_manager",
                return_value=_TrackingCM(),
            ),
            patch.object(
                registry_resolver.asyncio,
                "to_thread",
                side_effect=tracking_to_thread,
            ),
        ):
            entry = await registry_resolver._load_manifest_entry(uuid.uuid4(), None)

        assert "core.transform.reshape" in entry.manifest.actions
        assert entry.impl_index == {}
        assert events == ["session_enter", "session_exit", "to_thread"]


class TestResolveAction:
    """Tests for resolve_action function."""

    @pytest.mark.anyio
    async def test_resolve_action_success_and_lazy_impl_caching(self):
        """Test lazy per-action resolution skips untouched actions and caches hits."""
        manifest = _make_manifest(
            {
                "core.transform.reshape": {
                    "type": "udf",
                    "url": "tracecat_registry",
                    "module": "tracecat_registry.integrations.core.transform",
                    "name": "reshape",
                },
                "core.unused.broken": {
                    "type": "invalid_not_validated_until_used",
                },
            }
        )
        entry = registry_resolver.ManifestCacheEntry(manifest=manifest)

        lock = RegistryLock(
            origins={"tracecat_registry": "2024.12.10"},
            actions={"core.transform.reshape": "tracecat_registry"},
        )

        with (
            patch.object(
                registry_resolver,
                "_get_manifest_entry",
                new_callable=AsyncMock,
                return_value=entry,
            ),
            patch.object(
                registry_resolver,
                "_build_action_impl",
                wraps=registry_resolver._build_action_impl,
            ) as mock_build,
        ):
            first = await registry_resolver.resolve_action(
                "core.transform.reshape",
                lock,
                organization_id=uuid.uuid4(),
            )
            second = await registry_resolver.resolve_action(
                "core.transform.reshape",
                lock,
                organization_id=uuid.uuid4(),
            )

        assert first is second
        assert first.type == "udf"
        assert first.module == "tracecat_registry.integrations.core.transform"
        assert first.origin == "tracecat_registry"
        mock_build.assert_called_once()

    @pytest.mark.anyio
    async def test_resolve_action_not_bound_error(self):
        """Test error when action is not bound in lock."""
        lock = RegistryLock(
            origins={"tracecat_registry": "2024.12.10"},
            actions={},  # No actions bound
        )

        with pytest.raises(RegistryError) as exc_info:
            await registry_resolver.resolve_action(
                "core.transform.reshape",
                lock,
                organization_id=uuid.uuid4(),
            )

        assert "not bound in registry_lock" in str(exc_info.value)

    def test_resolve_action_origin_not_found_error(self):
        """Test error when origin is not in lock.

        Note: RegistryLock model validation now prevents creating locks with
        actions referencing non-existent origins. This test verifies the
        validation error is raised at model construction time.
        """
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            RegistryLock(
                origins={},  # No origins
                actions={"core.transform.reshape": "tracecat_registry"},
            )

        assert "Actions reference unknown origins" in str(exc_info.value)

    def test_registry_lock_rejects_unknown_fingerprint_origin(self):
        """Test error when an origin fingerprint is not in the lock origins."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            RegistryLock(
                origins={"tracecat_registry": "2024.12.10"},
                actions={},
                origin_fingerprints={"missing_origin": "fingerprint"},
            )

        assert "Origin fingerprints reference unknown origins" in str(exc_info.value)


class TestPrefetchLock:
    """Tests for prefetch_lock function."""

    @pytest.mark.anyio
    async def test_prefetch_lock_default_origin_does_not_check_custom_entitlement(self):
        lock = RegistryLock(origins={"tracecat_registry": "2024.12.10"}, actions={})
        manifest = _make_manifest({})

        with (
            patch.object(
                registry_resolver,
                "_has_custom_registry_entitlement",
                new_callable=AsyncMock,
            ) as mock_has_entitlement,
            patch.object(
                registry_resolver,
                "_get_manifest_entry",
                new_callable=AsyncMock,
                return_value=registry_resolver.ManifestCacheEntry(manifest=manifest),
            ) as mock_get_manifest_entry,
        ):
            await registry_resolver.prefetch_lock(lock, organization_id=uuid.uuid4())

        mock_has_entitlement.assert_not_awaited()
        mock_get_manifest_entry.assert_awaited_once()

    @pytest.mark.anyio
    async def test_prefetch_lock_fetches_all_lock_origins(self):
        custom_origin = "git+ssh://git@github.com/acme/custom.git"
        lock = RegistryLock(
            origins={
                "tracecat_registry": "2024.12.10",
                custom_origin: "v1",
            },
            actions={"tools.custom.only_action": custom_origin},
        )
        manifest = _make_manifest({})
        organization_id = uuid.uuid4()

        with (
            patch.object(
                registry_resolver,
                "_has_custom_registry_entitlement",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_has_entitlement,
            patch.object(
                registry_resolver,
                "_get_manifest_entry",
                new_callable=AsyncMock,
                return_value=registry_resolver.ManifestCacheEntry(manifest=manifest),
            ) as mock_get_manifest_entry,
        ):
            await registry_resolver.prefetch_lock(lock, organization_id=organization_id)

        mock_has_entitlement.assert_awaited_once()
        assert mock_get_manifest_entry.await_count == 2
        mock_get_manifest_entry.assert_any_await(
            "tracecat_registry",
            "2024.12.10",
            organization_id,
        )
        mock_get_manifest_entry.assert_any_await(
            custom_origin,
            "v1",
            organization_id,
        )

    @pytest.mark.anyio
    async def test_prefetch_lock_custom_origin_requires_entitlement(self):
        custom_origin = "git+ssh://git@github.com/acme/custom.git"
        lock = RegistryLock(
            origins={custom_origin: "v1"},
            actions={"tools.custom.only_action": custom_origin},
        )

        with (
            patch.object(
                registry_resolver,
                "_has_custom_registry_entitlement",
                new_callable=AsyncMock,
                return_value=False,
            ) as mock_has_entitlement,
            patch.object(
                registry_resolver,
                "_get_manifest_entry",
                new_callable=AsyncMock,
            ) as mock_get_manifest_entry,
        ):
            with pytest.raises(
                EntitlementRequired, match="custom_registry"
            ) as exc_info:
                await registry_resolver.prefetch_lock(
                    lock,
                    organization_id=uuid.uuid4(),
                )

        assert exc_info.value.detail is not None
        assert exc_info.value.detail["entitlement"] == "custom_registry"
        assert exc_info.value.detail["unavailable_actions"] == [
            "tools.custom.only_action"
        ]
        assert exc_info.value.detail["unavailable_origin_count"] == 1
        assert "tools.custom.only_action" in str(exc_info.value)
        assert custom_origin not in str(exc_info.value)
        mock_has_entitlement.assert_awaited_once()
        mock_get_manifest_entry.assert_not_awaited()

    @pytest.mark.anyio
    async def test_prefetch_lock_custom_origin_succeeds_when_entitled(self):
        lock = RegistryLock(
            origins={"git+ssh://git@github.com/acme/custom.git": "v1"},
            actions={},
        )
        manifest = _make_manifest({})

        with (
            patch.object(
                registry_resolver,
                "_has_custom_registry_entitlement",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_has_entitlement,
            patch.object(
                registry_resolver,
                "_get_manifest_entry",
                new_callable=AsyncMock,
                return_value=registry_resolver.ManifestCacheEntry(manifest=manifest),
            ) as mock_get_manifest_entry,
        ):
            await registry_resolver.prefetch_lock(lock, organization_id=uuid.uuid4())

        mock_has_entitlement.assert_awaited_once()
        mock_get_manifest_entry.assert_awaited_once()


class TestCollectActionSecretsFromManifest:
    """Tests for collect_action_secrets_from_manifest function."""

    @pytest.mark.anyio
    async def test_collect_udf_secrets(self):
        """Test collecting secrets from UDF action."""
        from tracecat_registry._internal.models import RegistrySecret

        manifest = _make_manifest(
            {
                "tools.api.call": {
                    "type": "udf",
                    "url": "tracecat_registry",
                    "module": "tracecat_registry.integrations.tools.api",
                    "name": "call",
                }
            }
        )
        manifest.actions["tools.api.call"].secrets = [
            RegistrySecret(name="api_key", keys=["API_KEY"])
        ]

        lock = RegistryLock(
            origins={"tracecat_registry": "2024.12.10"},
            actions={"tools.api.call": "tracecat_registry"},
        )

        with patch.object(
            registry_resolver,
            "_get_manifest_entry",
            new_callable=AsyncMock,
            return_value=registry_resolver.ManifestCacheEntry(manifest=manifest),
        ):
            secrets = await registry_resolver.collect_action_secrets_from_manifest(
                "tools.api.call",
                lock,
                organization_id=uuid.uuid4(),
            )

        assert len(secrets) == 1
        secret = list(secrets)[0]
        assert secret.name == "api_key"

    @pytest.mark.anyio
    async def test_collect_secrets_action_not_bound_error(self):
        """Test error when action is not bound."""
        lock = RegistryLock(
            origins={"tracecat_registry": "2024.12.10"},
            actions={},
        )

        with pytest.raises(RegistryError) as exc_info:
            await registry_resolver.collect_action_secrets_from_manifest(
                "tools.api.call",
                lock,
                organization_id=uuid.uuid4(),
            )

        assert "not bound in registry_lock" in str(exc_info.value)


def _make_template_definition_dict(
    *,
    namespace: str,
    name: str,
    expects: dict[str, dict],
    step_args: dict[str, object] | None = None,
    step_action: str = "core.bench.noop",
) -> dict:
    args = (
        step_args
        if step_args is not None
        else {field_name: f"${{{{ inputs.{field_name} }}}}" for field_name in expects}
    )
    return {
        "name": name,
        "namespace": namespace,
        "title": f"{namespace}.{name}",
        "description": "Test template",
        "display_group": "Testing",
        "expects": expects,
        "steps": [
            {
                "ref": "run",
                "action": step_action,
                "args": args,
            }
        ],
        "returns": "${{ steps.run.result }}",
    }


def _make_template_manifest(
    action_name: str,
    expects: dict[str, dict],
    *,
    step_action: str = "core.bench.noop",
) -> RegistryVersionManifest:
    namespace, name = action_name.rsplit(".", 1)
    return _make_manifest(
        {
            action_name: {
                "type": "template",
                "template_action": {
                    "definition": _make_template_definition_dict(
                        namespace=namespace,
                        name=name,
                        expects=expects,
                        step_action=step_action,
                    )
                },
            },
            step_action: {
                "type": "udf",
                "url": "tracecat_registry",
                "module": "tracecat_registry.test",
                "name": "noop",
            },
        }
    )


class TestTemplateActionModelCache:
    """Tests for cached template definitions and compiled Pydantic args models."""

    @pytest.mark.anyio
    async def test_template_action_caches_definition_and_args_model_across_invocations(
        self,
    ):
        """Repeated template executions reuse both TemplateActionDefinition and args_model."""
        action_name = "tools.acme.notify"
        step_action = "core.bench.noop"
        manifest = _make_template_manifest(
            action_name,
            expects={
                "message": {"type": "str"},
                "tags": {"type": "list[str]", "default": ["default"]},
            },
            step_action=step_action,
        )
        entry = registry_resolver.ManifestCacheEntry(manifest=manifest)
        lock = RegistryLock(
            origins={"tracecat_registry": "1.0.0"},
            actions={
                action_name: "tracecat_registry",
                step_action: "tracecat_registry",
            },
        )
        org_id = uuid.uuid4()
        ws_id = uuid.uuid4()
        role = Role(
            type="service",
            user_id=uuid.uuid4(),
            organization_id=org_id,
            workspace_id=ws_id,
            service_id="tracecat-executor",
        )
        ctx = executor_service.DispatchActionContext(role=role)
        run_input = RunActionInput(
            task=ActionStatement(ref="t1", action=action_name, args={"message": "hi"}),
            exec_context=create_default_execution_context(),
            run_context=RunContext(
                wf_id=WorkflowUUID.from_legacy("wf-" + "0" * 32),
                wf_exec_id="wf-" + "0" * 32 + ":exec-" + "0" * 32,
                wf_run_id=uuid.uuid4(),
                environment="default",
                logical_time=datetime.now(UTC),
            ),
            registry_lock=lock,
        )

        class _EchoBackend:
            async def execute(self, **kwargs: object) -> ExecutorResultSuccess:
                rc = kwargs["resolved_context"]
                assert isinstance(rc, ResolvedContext)
                return ExecutorResultSuccess(result=dict(rc.evaluated_args))

        with (
            patch.object(
                registry_resolver,
                "_get_manifest_entry",
                new_callable=AsyncMock,
                return_value=entry,
            ),
            patch.object(
                executor_service,
                "_mint_action_executor_token",
                return_value="tok",
            ),
            patch.object(
                TemplateActionDefinition,
                "model_validate",
                wraps=TemplateActionDefinition.model_validate,
            ) as validate_spy,
            patch.object(
                executor_service,
                "create_expectation_model",
                wraps=create_expectation_model,
            ) as create_model_spy,
        ):
            impl = await registry_resolver.resolve_action(action_name, lock, org_id)
            assert impl.get_cached_template_definition() is not None

            resolved = ResolvedContext(
                action_impl=impl,
                evaluated_args={"message": "hello"},
                workspace_id=str(ws_id),
                workflow_id=str(run_input.run_context.wf_id),
                run_id=str(run_input.run_context.wf_run_id),
                executor_token="tok",
            )
            first = await executor_service._execute_template_action(
                backend=_EchoBackend(),  # ty: ignore[invalid-argument-type]
                input=run_input,
                ctx=ctx,
                resolved_context=resolved,
                timeout=30.0,
                provenance={},
            )
            # Mutate returned default list to verify cached defaults stay isolated.
            first["tags"].append("mutated")

            second = await executor_service._execute_template_action(
                backend=_EchoBackend(),  # ty: ignore[invalid-argument-type]
                input=run_input,
                ctx=ctx,
                resolved_context=resolved,
                timeout=30.0,
                provenance={},
            )

        assert validate_spy.call_count == 0
        assert create_model_spy.call_count == 1
        assert create_model_spy.call_args.kwargs["include_ui_metadata"] is False
        assert second == {"message": "hello", "tags": ["default"]}
        assert impl.get_cached_template_args_model() is not None

    @pytest.mark.anyio
    async def test_org_templates_with_same_action_name_never_share_cached_args_model(
        self,
    ):
        """Org A and Org B templates with identical action names stay strictly isolated."""
        org_a = uuid.uuid4()
        org_b = uuid.uuid4()
        vid_a = uuid.uuid4()
        vid_b = uuid.uuid4()
        custom_origin = "git+ssh://git@github.com/shared/custom.git"
        action_name = "acme.custom.dispatch"
        step_action = "core.bench.noop"

        entry_a = registry_resolver.ManifestCacheEntry(
            manifest=_make_template_manifest(
                action_name,
                expects={"ticket_id": {"type": "int"}},
                step_action=step_action,
            )
        )
        entry_b = registry_resolver.ManifestCacheEntry(
            manifest=_make_template_manifest(
                action_name,
                expects={"channel": {"type": 'enum["ops", "sec"]'}},
                step_action=step_action,
            )
        )

        lock_a = RegistryLock(
            origins={custom_origin: "v1"},
            actions={action_name: custom_origin, step_action: custom_origin},
        )
        lock_b = RegistryLock(
            origins={custom_origin: "v2"},
            actions={action_name: custom_origin, step_action: custom_origin},
        )

        async def resolve_id(
            _origin: str, _version: str, organization_id: uuid.UUID | None
        ) -> uuid.UUID:
            return vid_a if organization_id == org_a else vid_b

        async def load_entry(
            _version_id: uuid.UUID, organization_id: uuid.UUID | None
        ) -> registry_resolver.ManifestCacheEntry:
            return entry_a if organization_id == org_a else entry_b

        class _EchoBackend:
            async def execute(self, **kwargs: object) -> ExecutorResultSuccess:
                rc = kwargs["resolved_context"]
                assert isinstance(rc, ResolvedContext)
                return ExecutorResultSuccess(result=dict(rc.evaluated_args))

        def _make_ctx_and_input(
            org_id: uuid.UUID, lock: RegistryLock
        ) -> tuple[executor_service.DispatchActionContext, RunActionInput, uuid.UUID]:
            ws_id = uuid.uuid4()
            role = Role(
                type="service",
                user_id=uuid.uuid4(),
                organization_id=org_id,
                workspace_id=ws_id,
                service_id="tracecat-executor",
            )
            run_input = RunActionInput(
                task=ActionStatement(ref="t1", action=action_name, args={}),
                exec_context=create_default_execution_context(),
                run_context=RunContext(
                    wf_id=WorkflowUUID.from_legacy("wf-" + "0" * 32),
                    wf_exec_id="wf-" + "0" * 32 + ":exec-" + "0" * 32,
                    wf_run_id=uuid.uuid4(),
                    environment="default",
                    logical_time=datetime.now(UTC),
                ),
                registry_lock=lock,
            )
            return executor_service.DispatchActionContext(role=role), run_input, ws_id

        with (
            patch.object(
                registry_resolver,
                "_resolve_version_id",
                new_callable=AsyncMock,
                side_effect=resolve_id,
            ),
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                new_callable=AsyncMock,
                side_effect=load_entry,
            ),
            patch.object(
                executor_service,
                "_mint_action_executor_token",
                return_value="tok",
            ),
        ):
            impl_a = await registry_resolver.resolve_action(action_name, lock_a, org_a)
            impl_b = await registry_resolver.resolve_action(action_name, lock_b, org_b)

            ctx_a, input_a, ws_a = _make_ctx_and_input(org_a, lock_a)
            ctx_b, input_b, ws_b = _make_ctx_and_input(org_b, lock_b)

            res_a = await executor_service._execute_template_action(
                backend=_EchoBackend(),  # ty: ignore[invalid-argument-type]
                input=input_a,
                ctx=ctx_a,
                resolved_context=ResolvedContext(
                    action_impl=impl_a,
                    evaluated_args={"ticket_id": 42},
                    workspace_id=str(ws_a),
                    workflow_id=str(input_a.run_context.wf_id),
                    run_id=str(input_a.run_context.wf_run_id),
                    executor_token="tok",
                ),
                timeout=30.0,
                provenance={},
            )
            res_b = await executor_service._execute_template_action(
                backend=_EchoBackend(),  # ty: ignore[invalid-argument-type]
                input=input_b,
                ctx=ctx_b,
                resolved_context=ResolvedContext(
                    action_impl=impl_b,
                    evaluated_args={"channel": "sec"},
                    workspace_id=str(ws_b),
                    workflow_id=str(input_b.run_context.wf_id),
                    run_id=str(input_b.run_context.wf_run_id),
                    executor_token="tok",
                ),
                timeout=30.0,
                provenance={},
            )

            assert res_a == {"ticket_id": 42}
            assert res_b == {"channel": "sec"}
            assert impl_a is not impl_b
            assert (
                impl_a.get_cached_template_definition()
                is not impl_b.get_cached_template_definition()
            )
            assert (
                impl_a.get_cached_template_args_model()
                is not impl_b.get_cached_template_args_model()
            )

            # Cross-org payloads must fail validation against the other org's cached model.
            with pytest.raises(RegistryValidationError):
                await executor_service._execute_template_action(
                    backend=_EchoBackend(),  # ty: ignore[invalid-argument-type]
                    input=input_a,
                    ctx=ctx_a,
                    resolved_context=ResolvedContext(
                        action_impl=impl_a,
                        evaluated_args={"channel": "sec"},
                        workspace_id=str(ws_a),
                        workflow_id=str(input_a.run_context.wf_id),
                        run_id=str(input_a.run_context.wf_run_id),
                        executor_token="tok",
                    ),
                    timeout=30.0,
                    provenance={},
                )

    def test_action_implementation_cache_invalidates_on_copy_and_preserves_equality(
        self,
    ):
        """model_copy with a new template_definition drops stale cache; equality ignores cache."""
        raw_a = _make_template_definition_dict(
            namespace="tools.test",
            name="one",
            expects={"x": {"type": "int"}},
        )
        raw_b = _make_template_definition_dict(
            namespace="tools.test",
            name="one",
            expects={"y": {"type": "str"}},
        )
        impl_cached = ActionImplementation(
            type="template",
            action_name="tools.test.one",
            template_definition=raw_a,
        )
        impl_uncached = ActionImplementation(
            type="template",
            action_name="tools.test.one",
            template_definition=raw_a,
        )
        parsed_a = TemplateActionDefinition.model_validate(raw_a)
        model_a = create_expectation_model(parsed_a.expects, include_ui_metadata=False)
        impl_cached.cache_template_action(parsed_a, args_model=model_a)

        assert impl_cached == impl_uncached
        assert "_compiled_template" not in impl_cached.model_dump()
        assert impl_cached.get_cached_template_definition() is parsed_a
        assert impl_cached.get_cached_template_args_model() is model_a

        # Replacing template_definition via model_copy must not expose stale cache.
        copied = impl_cached.model_copy(update={"template_definition": raw_b})
        assert copied.get_cached_template_definition() is None
        assert copied.get_cached_template_args_model() is None

    @pytest.mark.anyio
    async def test_invalid_template_expects_raises_at_execution_and_is_not_cached(
        self,
    ):
        """Invalid expects type fails with RegistryValidationError at runtime, not resolve."""
        action_name = "tools.acme.bad_schema"
        step_action = "core.bench.noop"
        manifest = _make_template_manifest(
            action_name,
            expects={"broken": {"type": "list"}},
            step_action=step_action,
        )
        entry = registry_resolver.ManifestCacheEntry(manifest=manifest)
        lock = RegistryLock(
            origins={"tracecat_registry": "1.0.0"},
            actions={
                action_name: "tracecat_registry",
                step_action: "tracecat_registry",
            },
        )
        org_id = uuid.uuid4()
        ws_id = uuid.uuid4()
        role = Role(
            type="service",
            user_id=uuid.uuid4(),
            organization_id=org_id,
            workspace_id=ws_id,
            service_id="tracecat-executor",
        )
        run_input = RunActionInput(
            task=ActionStatement(ref="t1", action=action_name, args={}),
            exec_context=create_default_execution_context(),
            run_context=RunContext(
                wf_id=WorkflowUUID.from_legacy("wf-" + "0" * 32),
                wf_exec_id="wf-" + "0" * 32 + ":exec-" + "0" * 32,
                wf_run_id=uuid.uuid4(),
                environment="default",
                logical_time=datetime.now(UTC),
            ),
            registry_lock=lock,
        )

        class _NoopBackend:
            async def execute(self, **_kwargs: object) -> ExecutorResultSuccess:
                return ExecutorResultSuccess(result={})

        with patch.object(
            registry_resolver,
            "_get_manifest_entry",
            new_callable=AsyncMock,
            return_value=entry,
        ):
            impl = await registry_resolver.resolve_action(action_name, lock, org_id)

        assert impl.get_cached_template_definition() is not None
        assert impl.get_cached_template_args_model() is None

        with pytest.raises(RegistryValidationError):
            await executor_service._execute_template_action(
                backend=_NoopBackend(),  # ty: ignore[invalid-argument-type]
                input=run_input,
                ctx=executor_service.DispatchActionContext(role=role),
                resolved_context=ResolvedContext(
                    action_impl=impl,
                    evaluated_args={"broken": []},
                    workspace_id=str(ws_id),
                    workflow_id=str(run_input.run_context.wf_id),
                    run_id=str(run_input.run_context.wf_run_id),
                    executor_token="tok",
                ),
                timeout=30.0,
                provenance={},
            )

        assert impl.get_cached_template_args_model() is None


class TestReplacedBuiltinAction:
    """A custom action and a built-in one share the name ``tools.acme.lookup``."""

    CUSTOM = "git+ssh://git@example.com/acme/custom-registry.git"
    BUILTIN = "tracecat_registry"
    LOOKUP = "tools.acme.lookup"

    @pytest.fixture(autouse=True)
    def manifests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def build(origin: str, templates: dict[str, str]) -> RegistryVersionManifest:
            actions: dict[str, dict] = {
                self.LOOKUP: {
                    "type": "udf",
                    "url": origin,
                    "module": "acme.lookup",
                    "name": "lookup",
                }
            }
            for template, step in templates.items():
                namespace, name = template.rsplit(".", 1)
                definition = _make_template_definition_dict(
                    namespace=namespace, name=name, expects={}, step_action=step
                )
                actions[template] = {
                    "type": "template",
                    "template_action": {"definition": definition},
                }
            manifest = _make_manifest(actions)
            secret = "acme_builtin" if origin == self.BUILTIN else "acme_custom"
            manifest.actions[self.LOOKUP].secrets = [
                RegistrySecret(name=secret, keys=["API_KEY"])
            ]
            return manifest

        entries = {
            self.BUILTIN: registry_resolver.ManifestCacheEntry(
                manifest=build(
                    self.BUILTIN,
                    {
                        "tools.acme.report": self.LOOKUP,
                        "tools.acme.digest": "tools.acme.report",
                    },
                )
            ),
            self.CUSTOM: registry_resolver.ManifestCacheEntry(
                manifest=build(
                    self.CUSTOM,
                    {
                        "tools.custom.report": self.LOOKUP,
                        "tools.custom.nested": "tools.custom.report",
                        "tools.custom.digest": "tools.acme.digest",
                    },
                )
            ),
        }

        async def get_entry(
            origin: str, version: str, organization_id: uuid.UUID
        ) -> registry_resolver.ManifestCacheEntry:
            return entries[origin]

        monkeypatch.setattr(registry_resolver, "_get_manifest_entry", get_entry)
        monkeypatch.setattr(
            executor_service, "_mint_action_executor_token", lambda *_: "tok"
        )

    async def _run(self, action: str, lock: RegistryLock) -> tuple[list[str], set[str]]:
        """Run an action; return the origins its UDFs ran from and its secrets."""
        role = Role(
            type="service",
            user_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            service_id="tracecat-executor",
        )
        assert role.organization_id is not None
        run_input = RunActionInput(
            task=ActionStatement(ref="t1", action=action, args={}),
            exec_context=create_default_execution_context(),
            run_context=RunContext(
                wf_id=WorkflowUUID.from_legacy("wf-" + "0" * 32),
                wf_exec_id="wf-" + "0" * 32 + ":exec-" + "0" * 32,
                wf_run_id=uuid.uuid4(),
                environment="default",
                logical_time=datetime.now(UTC),
            ),
            registry_lock=lock,
        )
        origins: list[str] = []

        class _RecordingBackend:
            async def execute(self, **kwargs: object) -> ExecutorResultSuccess:
                context = kwargs["resolved_context"]
                assert isinstance(context, ResolvedContext)
                assert context.action_impl.origin is not None
                origins.append(context.action_impl.origin)
                return ExecutorResultSuccess(result=None)

        impl = await registry_resolver.resolve_action(
            action, lock, role.organization_id
        )
        await executor_service._invoke_step(
            backend=_RecordingBackend(),  # ty: ignore[invalid-argument-type] -- only execute() is used
            resolved_context=ResolvedContext(
                action_impl=impl,
                evaluated_args={},
                workspace_id=str(role.workspace_id),
                workflow_id=str(run_input.run_context.wf_id),
                run_id=str(run_input.run_context.wf_run_id),
                executor_token="tok",
            ),
            input=run_input,
            ctx=executor_service.DispatchActionContext(role=role),
            timeout=30.0,
            provenance={},
        )
        secrets = await registry_resolver.collect_action_secrets_from_manifest(
            action, lock, role.organization_id
        )
        return origins, {s.name for s in secrets if isinstance(s, RegistrySecret)}

    @pytest.mark.anyio
    async def test_one_run_uses_both_with_their_own_secrets(self) -> None:
        """Direct and custom-template uses run the custom action; a built-in
        template's step stays built-in, at every depth."""
        lock = RegistryLock(
            origins={self.BUILTIN: "2.0", self.CUSTOM: "1.0"},
            actions={
                self.LOOKUP: self.CUSTOM,
                "tools.acme.report": self.BUILTIN,
                "tools.acme.digest": self.BUILTIN,
                "tools.custom.report": self.CUSTOM,
                "tools.custom.nested": self.CUSTOM,
                "tools.custom.digest": self.CUSTOM,
            },
        )
        custom = ([self.CUSTOM], {"acme_custom"})
        builtin = ([self.BUILTIN], {"acme_builtin"})

        assert {action: await self._run(action, lock) for action in lock.actions} == {
            self.LOOKUP: custom,
            "tools.custom.report": custom,
            "tools.custom.nested": custom,
            "tools.acme.report": builtin,
            "tools.acme.digest": builtin,
            "tools.custom.digest": builtin,
        }

    @pytest.mark.anyio
    async def test_saved_lock_keeps_its_origins(self) -> None:
        """Locks stored before a name existed in both registries run as saved."""
        builtin_lock = RegistryLock.model_validate(
            {
                "origins": {self.BUILTIN: "2.0"},
                "actions": {
                    self.LOOKUP: self.BUILTIN,
                    "tools.acme.report": self.BUILTIN,
                },
            }
        )
        custom_lock = RegistryLock.model_validate(
            {
                "origins": {self.BUILTIN: "1.0", self.CUSTOM: "1.0"},
                "actions": {
                    self.LOOKUP: self.CUSTOM,
                    "tools.custom.report": self.CUSTOM,
                },
            }
        )

        for action in builtin_lock.actions:
            assert (await self._run(action, builtin_lock))[0] == [self.BUILTIN]
        for action in custom_lock.actions:
            assert (await self._run(action, custom_lock))[0] == [self.CUSTOM]
