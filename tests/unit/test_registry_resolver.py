"""Unit tests for registry resolver module."""

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tracecat.exceptions import EntitlementRequired, RegistryError
from tracecat.executor import registry_resolver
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
    """Tests for cache scoping, fingerprinting, coalescing, and retry behavior."""

    @pytest.mark.anyio
    async def test_platform_manifest_is_shared_across_organizations(self):
        manifest = _make_manifest({})
        entry = registry_resolver.ManifestCacheEntry(manifest=manifest)

        with patch.object(
            registry_resolver,
            "_load_manifest_entry",
            new_callable=AsyncMock,
            return_value=entry,
        ) as mock_load:
            first = await registry_resolver._get_manifest_entry(
                "tracecat_registry", "v1", uuid.uuid4(), "fp-1"
            )
            second = await registry_resolver._get_manifest_entry(
                "tracecat_registry", "v1", uuid.uuid4(), "fp-1"
            )

        assert first is second
        mock_load.assert_awaited_once_with("tracecat_registry", "v1", None)

    @pytest.mark.anyio
    async def test_org_manifest_remains_scoped_to_organization(self):
        manifest = _make_manifest({})
        entry = registry_resolver.ManifestCacheEntry(manifest=manifest)
        first_org = uuid.uuid4()
        second_org = uuid.uuid4()

        with patch.object(
            registry_resolver,
            "_load_manifest_entry",
            new_callable=AsyncMock,
            return_value=entry,
        ) as mock_load:
            await registry_resolver._get_manifest_entry(
                "custom_registry", "v1", first_org, "fp-1"
            )
            await registry_resolver._get_manifest_entry(
                "custom_registry", "v1", second_org, "fp-1"
            )

        assert mock_load.await_count == 2
        mock_load.assert_any_await("custom_registry", "v1", first_org)
        mock_load.assert_any_await("custom_registry", "v1", second_org)

    @pytest.mark.anyio
    async def test_fingerprinted_cache_has_no_ttl_and_unfingerprinted_keeps_ttl(self):
        entry = registry_resolver.ManifestCacheEntry(manifest=_make_manifest({}))
        loop = asyncio.get_running_loop()
        real_call_later = loop.call_later
        scheduled_ttls: list[float] = []

        def tracking_call_later(delay, callback, *args, **kwargs):
            scheduled_ttls.append(delay)
            return real_call_later(delay, callback, *args, **kwargs)

        with (
            patch.object(
                registry_resolver,
                "_load_manifest_entry",
                new_callable=AsyncMock,
                return_value=entry,
            ) as mock_load,
            patch.object(loop, "call_later", side_effect=tracking_call_later),
        ):
            # Fingerprinted lookups schedule no TTL timer.
            await registry_resolver._get_manifest_entry(
                "tracecat_registry", "1.0.0", uuid.uuid4(), "fp-a"
            )
            await registry_resolver._get_manifest_entry(
                "custom_registry", "1.0.0", uuid.uuid4(), "fp-b"
            )
            assert scheduled_ttls == []

            # Un-fingerprinted legacy lookups schedule the 60 s TTL timer.
            await registry_resolver._get_manifest_entry(
                "tracecat_registry", "1.0.0", uuid.uuid4(), None
            )
            await registry_resolver._get_manifest_entry(
                "custom_registry", "1.0.0", uuid.uuid4(), None
            )
            assert scheduled_ttls == [
                registry_resolver.MANIFEST_CACHE_TTL_SECONDS,
                registry_resolver.MANIFEST_CACHE_TTL_SECONDS,
            ]
            assert mock_load.await_count == 4

    @pytest.mark.anyio
    async def test_force_sync_with_same_version_string_and_new_fingerprint_reloads_manifest(
        self,
    ):
        """Force sync reuses the version string with new content; new fingerprint must reload."""
        org_id = uuid.uuid4()
        action_name = "core.transform.reshape"
        v1_entry = registry_resolver.ManifestCacheEntry(
            manifest=_make_manifest(
                {
                    action_name: {
                        "type": "udf",
                        "url": "tracecat_registry",
                        "module": "tracecat_registry.v1",
                        "name": "reshape_old",
                    }
                }
            )
        )
        v2_entry = registry_resolver.ManifestCacheEntry(
            manifest=_make_manifest(
                {
                    action_name: {
                        "type": "udf",
                        "url": "tracecat_registry",
                        "module": "tracecat_registry.v2",
                        "name": "reshape_new",
                    }
                }
            )
        )

        lock_before = RegistryLock(
            origins={"tracecat_registry": "1.0.0"},
            actions={action_name: "tracecat_registry"},
            origin_fingerprints={"tracecat_registry": "fp-before-force-sync"},
        )
        lock_after = RegistryLock(
            origins={"tracecat_registry": "1.0.0"},
            actions={action_name: "tracecat_registry"},
            origin_fingerprints={"tracecat_registry": "fp-after-force-sync"},
        )

        with patch.object(
            registry_resolver,
            "_load_manifest_entry",
            new_callable=AsyncMock,
            side_effect=[v1_entry, v2_entry],
        ) as mock_load:
            before_impl = await registry_resolver.resolve_action(
                action_name, lock_before, organization_id=org_id
            )
            after_impl = await registry_resolver.resolve_action(
                action_name, lock_after, organization_id=org_id
            )

        assert before_impl.module == "tracecat_registry.v1"
        assert before_impl.name == "reshape_old"
        assert after_impl.module == "tracecat_registry.v2"
        assert after_impl.name == "reshape_new"
        assert mock_load.await_count == 2

    @pytest.mark.anyio
    async def test_concurrent_orgs_resolve_action_same_origin_version_get_own_manifests(
        self,
    ):
        """Two orgs calling resolve_action concurrently for the same origin/version get isolated impls."""
        org_a = uuid.uuid4()
        org_b = uuid.uuid4()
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

        async def load_for_org(
            _origin: str, _version: str, organization_id: uuid.UUID | None
        ) -> registry_resolver.ManifestCacheEntry:
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                barrier.set()
            await barrier.wait()
            return entry_a if organization_id == org_a else entry_b

        lock_a = RegistryLock(
            origins={custom_origin: "v1"},
            actions={action_name: custom_origin},
            origin_fingerprints={custom_origin: "fp-same"},
        )
        lock_b = RegistryLock(
            origins={custom_origin: "v1"},
            actions={action_name: custom_origin},
            origin_fingerprints={custom_origin: "fp-same"},
        )

        with patch.object(
            registry_resolver,
            "_load_manifest_entry",
            new_callable=AsyncMock,
            side_effect=load_for_org,
        ) as mock_load:
            impl_a, impl_b = await asyncio.gather(
                registry_resolver.resolve_action(action_name, lock_a, org_a),
                registry_resolver.resolve_action(action_name, lock_b, org_b),
            )
            impl_a_cached, impl_b_cached = await asyncio.gather(
                registry_resolver.resolve_action(action_name, lock_a, org_a),
                registry_resolver.resolve_action(action_name, lock_b, org_b),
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
        manifest = _make_manifest({})
        entry = registry_resolver.ManifestCacheEntry(manifest=manifest)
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
        with patch.object(
            registry_resolver,
            "_load_manifest_entry",
            side_effect=load_once,
        ):
            tasks = [
                asyncio.create_task(
                    registry_resolver._get_manifest_entry(
                        "tracecat_registry", "v1", organization_id, "fp-1"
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
        manifest = _make_manifest({})
        entry = registry_resolver.ManifestCacheEntry(manifest=manifest)

        with patch.object(
            registry_resolver,
            "_load_manifest_entry",
            new_callable=AsyncMock,
            side_effect=[RegistryError("temporary failure"), entry],
        ) as mock_load:
            with pytest.raises(RegistryError, match="temporary failure"):
                await registry_resolver._get_manifest_entry(
                    "tracecat_registry", "v1", uuid.uuid4(), "fp-1"
                )
            result = await registry_resolver._get_manifest_entry(
                "tracecat_registry", "v1", uuid.uuid4(), "fp-1"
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
            entry = await registry_resolver._load_manifest_entry(
                "tracecat_registry", "v1", None
            )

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
            origin_fingerprints={"tracecat_registry": "fp-1"},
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
            origin_fingerprints={
                "tracecat_registry": "fp-platform",
                custom_origin: "fp-custom",
            },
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
            "fp-platform",
        )
        mock_get_manifest_entry.assert_any_await(
            custom_origin,
            "v1",
            organization_id,
            "fp-custom",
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
        from tracecat_registry import RegistrySecret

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
