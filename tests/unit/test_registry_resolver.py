"""Unit tests for registry resolver module."""

import asyncio
import gc
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tracecat.exceptions import EntitlementRequired, RegistryError
from tracecat.executor import registry_resolver
from tracecat.registry.lock.types import RegistryLock
from tracecat.registry.manifest_cache import CachedManifest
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


def _make_cached_manifest(
    actions: dict[str, dict],
) -> CachedManifest:
    manifest = _make_manifest(actions)
    raw = manifest.model_dump_json()
    return CachedManifest(manifest=manifest, json_size=len(raw))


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
    """Tests for cache scoping, coalescing, isolation, eviction, and retry behavior."""

    @pytest.mark.anyio
    async def test_platform_manifest_is_shared_across_organizations(self):
        entry = _make_cached_manifest({})

        with patch.object(
            registry_resolver,
            "_load_manifest_entry",
            new_callable=AsyncMock,
            return_value=entry,
        ) as mock_load:
            first = await registry_resolver._get_manifest_entry(
                "tracecat_registry", "v1", uuid.uuid4()
            )
            second = await registry_resolver._get_manifest_entry(
                "tracecat_registry", "v1", uuid.uuid4()
            )

        assert first is second
        mock_load.assert_awaited_once_with("tracecat_registry", "v1", None)

    @pytest.mark.anyio
    async def test_org_manifest_remains_scoped_to_organization(self):
        first_entry = _make_cached_manifest(
            {
                "acme.org_a.only": {
                    "type": "udf",
                    "url": "custom_registry",
                    "module": "org_a.mod",
                    "name": "only",
                }
            }
        )
        second_entry = _make_cached_manifest(
            {
                "acme.org_b.only": {
                    "type": "udf",
                    "url": "custom_registry",
                    "module": "org_b.mod",
                    "name": "only",
                }
            }
        )
        first_org = uuid.uuid4()
        second_org = uuid.uuid4()

        async def load_for_org(
            _origin: str, _version: str, org_id: uuid.UUID | None
        ) -> CachedManifest:
            return first_entry if org_id == first_org else second_entry

        with patch.object(
            registry_resolver,
            "_load_manifest_entry",
            new_callable=AsyncMock,
            side_effect=load_for_org,
        ) as mock_load:
            res_a, res_b = await asyncio.gather(
                registry_resolver._get_manifest_entry(
                    "custom_registry", "v1", first_org
                ),
                registry_resolver._get_manifest_entry(
                    "custom_registry", "v1", second_org
                ),
            )
            # Repeat lookups must still return each org's own manifest.
            res_a_hit = await registry_resolver._get_manifest_entry(
                "custom_registry", "v1", first_org
            )
            res_b_hit = await registry_resolver._get_manifest_entry(
                "custom_registry", "v1", second_org
            )

        assert res_a is first_entry
        assert res_a_hit is first_entry
        assert res_b is second_entry
        assert res_b_hit is second_entry
        assert "acme.org_b.only" not in res_a.manifest.actions
        assert "acme.org_a.only" not in res_b.manifest.actions
        assert mock_load.await_count == 2
        mock_load.assert_any_await("custom_registry", "v1", first_org)
        mock_load.assert_any_await("custom_registry", "v1", second_org)

    @pytest.mark.anyio
    async def test_concurrent_platform_misses_are_coalesced(self):
        entry = _make_cached_manifest({})
        load_started = asyncio.Event()
        release_load = asyncio.Event()
        load_count = 0

        async def load_once(*_args: object) -> CachedManifest:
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
        entry = _make_cached_manifest({})

        with patch.object(
            registry_resolver,
            "_load_manifest_entry",
            new_callable=AsyncMock,
            side_effect=[RegistryError("temporary failure"), entry],
        ) as mock_load:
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
    async def test_load_manifest_entry_parses_json_off_loop(self):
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
        version_id = uuid.uuid4()

        mock_result = MagicMock()
        mock_result.one_or_none.return_value = (version_id, raw_json)
        mock_session = AsyncMock()
        mock_session.execute.return_value = mock_result

        class _FakeCM:
            async def __aenter__(self) -> AsyncMock:
                return mock_session

            async def __aexit__(self, *_args: object) -> bool:
                return False

        with (
            patch.object(
                registry_resolver,
                "get_async_session_context_manager",
                return_value=_FakeCM(),
            ),
            patch(
                "tracecat.registry.manifest_cache.asyncio.to_thread",
                wraps=asyncio.to_thread,
            ) as mock_to_thread,
        ):
            entry = await registry_resolver._load_manifest_entry(
                "tracecat_registry", "v1", None
            )

        assert entry.version_id == version_id
        assert entry.json_size == len(raw_json)
        assert "core.transform.reshape" in entry.manifest.actions
        mock_to_thread.assert_awaited_once()


class TestResolveAction:
    """Tests for resolve_action function."""

    @pytest.mark.anyio
    async def test_resolve_action_success_and_lazy_impl_caching(self):
        """Test lazy per-action resolution skips untouched actions and caches hits."""
        entry = _make_cached_manifest(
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

        # Dropping the CachedManifest frees its weak-keyed lazy impl cache.
        del entry
        gc.collect()
        assert len(registry_resolver._manifest_impl_cache) == 0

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
        entry = _make_cached_manifest({})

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
                return_value=entry,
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
        entry = _make_cached_manifest({})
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
                return_value=entry,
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
        entry = _make_cached_manifest({})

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
                return_value=entry,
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

        entry = _make_cached_manifest(
            {
                "tools.api.call": {
                    "type": "udf",
                    "url": "tracecat_registry",
                    "module": "tracecat_registry.integrations.tools.api",
                    "name": "call",
                }
            }
        )
        # Add secrets to the manifest action using proper RegistrySecret type
        entry.manifest.actions["tools.api.call"].secrets = [
            RegistrySecret(name="api_key", keys=["API_KEY"])
        ]

        lock = RegistryLock(
            origins={"tracecat_registry": "2024.12.10"},
            actions={"tools.api.call": "tracecat_registry"},
        )

        # Mock _get_manifest_entry to return our test data
        with patch.object(
            registry_resolver,
            "_get_manifest_entry",
            new_callable=AsyncMock,
            return_value=entry,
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
