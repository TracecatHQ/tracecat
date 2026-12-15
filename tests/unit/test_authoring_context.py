"""Unit tests for the shared workflow authoring-context module.

These cover the pure, infra-free pieces (schema/example/requirement shaping)
used by the MCP ``get_workflow_authoring_context`` tool, the
``/internal/workflows/authoring-context`` endpoint, and the
``core.workflow.get_authoring_context`` registry action. The DB- and
registry-backed builders (``build_action_contexts`` etc.) are exercised through
the MCP integration path.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from tracecat_registry._internal.models import RegistryOAuthSecret, RegistrySecret

from tracecat.agent.authoring_context import (
    ActionRequirementPayload,
    build_enabled_models,
    build_example_from_schema,
    evaluate_configuration,
    has_credential_alternative,
    list_unconfigured_actions,
    optional_secret_names,
)
from tracecat.integrations.enums import OAuthGrantType
from tracecat.integrations.schemas import ProviderKey


class TestBuildExampleFromSchema:
    """``build_example_from_schema`` derives a payload from required props."""

    def test_only_required_props_typed_by_json_type(self):
        schema = {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "count": {"type": "integer"},
                "ratio": {"type": "number"},
                "enabled": {"type": "boolean"},
                "items": {"type": "array"},
                "body": {"type": "object"},
                "anything": {},
                "optional": {"type": "string"},
            },
            "required": [
                "url",
                "count",
                "ratio",
                "enabled",
                "items",
                "body",
                "anything",
            ],
        }

        example = build_example_from_schema(schema)

        assert example == {
            "url": "example",
            "count": 1,
            "ratio": 1.0,
            "enabled": True,
            "items": [],
            "body": {},
            "anything": "value",
        }
        # Non-required props are never included.
        assert "optional" not in example

    def test_no_required_yields_empty_example(self):
        assert (
            build_example_from_schema({"properties": {"x": {"type": "string"}}}) == {}
        )


class TestOptionalSecretNames:
    """``optional_secret_names`` lists only optional *secret* requirements."""

    def test_filters_to_optional_secrets(self):
        requirements: list[ActionRequirementPayload] = [
            {
                "type": "secret",
                "name": "required_api",
                "required_keys": ["KEY"],
                "optional_keys": [],
                "optional": False,
            },
            {
                "type": "secret",
                "name": "ca_cert",
                "required_keys": [],
                "optional_keys": ["CERT"],
                "optional": True,
            },
            {
                "type": "oauth",
                "name": "github_oauth",
                "provider_id": "github",
                "grant_type": "authorization_code",
                "optional": True,
            },
        ]

        assert optional_secret_names(requirements) == ["ca_cert"]


class TestEvaluateConfiguration:
    """``evaluate_configuration`` reports readiness against the inventories."""

    def test_missing_secret_key_is_reported(self):
        requirements: list[ActionRequirementPayload] = [
            {
                "type": "secret",
                "name": "api",
                "required_keys": ["TOKEN"],
                "optional_keys": [],
                "optional": False,
            }
        ]

        configured, missing = evaluate_configuration(requirements, {"api": set()})

        assert configured is False
        assert missing == ["missing key: api.TOKEN"]

    def test_optional_secret_never_blocks(self):
        requirements: list[ActionRequirementPayload] = [
            {
                "type": "secret",
                "name": "ca_cert",
                "required_keys": ["CERT"],
                "optional_keys": [],
                "optional": True,
            }
        ]

        configured, missing = evaluate_configuration(requirements, {})

        assert configured is True
        assert missing == []

    def test_all_required_keys_present_is_configured(self):
        requirements: list[ActionRequirementPayload] = [
            {
                "type": "secret",
                "name": "api",
                "required_keys": ["TOKEN"],
                "optional_keys": [],
                "optional": False,
            }
        ]

        configured, missing = evaluate_configuration(requirements, {"api": {"TOKEN"}})

        assert configured is True
        assert missing == []


pytestmark = pytest.mark.anyio


class _AsyncContext:
    """Minimal async context manager yielding a fixed value."""

    def __init__(self, value: Any) -> None:
        self._value = value

    async def __aenter__(self) -> Any:
        return self._value

    async def __aexit__(self, *_args: Any) -> None:
        return None


class TestBuildEnabledModels:
    """``build_enabled_models`` surfaces workspace-scoped models as hints."""

    async def test_returns_workspace_models_with_agent_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace_id = uuid.uuid4()
        catalog_id = uuid.uuid4()
        role = SimpleNamespace(
            scopes=frozenset({"agent:read"}),
            workspace_id=workspace_id,
        )

        from tracecat.agent.catalog.schemas import WorkspaceAgentModelRead

        class _AccessService:
            async def get_workspace_models(self, ws_id: uuid.UUID) -> list[Any]:
                assert ws_id == workspace_id
                return [
                    WorkspaceAgentModelRead(
                        id=catalog_id,
                        custom_provider_id=None,
                        organization_id=None,
                        model_provider="anthropic",
                        model_name="claude-opus-4-8",
                        model_metadata=None,
                    )
                ]

        monkeypatch.setattr(
            "tracecat.agent.authoring_context.AgentModelAccessService.with_session",
            lambda role, session=None: _AsyncContext(_AccessService()),
        )

        models = await build_enabled_models(role=role)  # type: ignore[arg-type] -- SimpleNamespace role stub  # ty: ignore[invalid-argument-type]

        assert len(models) == 1
        assert models[0].catalog_id == str(catalog_id)
        assert models[0].model_name == "claude-opus-4-8"
        assert models[0].model_provider == "anthropic"

    async def test_exposes_catalog_reasoning_levels_and_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tracecat.agent.catalog.enums import ReasoningLevel
        from tracecat.agent.catalog.schemas import WorkspaceAgentModelRead

        workspace_id = uuid.uuid4()
        catalog_id = uuid.uuid4()
        role = SimpleNamespace(
            scopes=frozenset({"agent:read"}),
            workspace_id=workspace_id,
        )

        class _AccessService:
            async def get_workspace_models(self, ws_id: uuid.UUID) -> list[Any]:
                assert ws_id == workspace_id
                return [
                    WorkspaceAgentModelRead(
                        id=catalog_id,
                        custom_provider_id=None,
                        organization_id=None,
                        model_provider="openai",
                        model_name="gpt-5.4",
                        model_metadata={
                            "reasoning_levels": ["low", "medium", "high"],
                            "default_reasoning_level": "medium",
                        },
                    )
                ]

        monkeypatch.setattr(
            "tracecat.agent.authoring_context.AgentModelAccessService.with_session",
            lambda role, session=None: _AsyncContext(_AccessService()),
        )

        models = await build_enabled_models(role=role)  # type: ignore[arg-type] -- SimpleNamespace role stub  # ty: ignore[invalid-argument-type]

        assert len(models) == 1
        assert models[0].reasoning_levels == [
            ReasoningLevel.LOW,
            ReasoningLevel.MEDIUM,
            ReasoningLevel.HIGH,
        ]
        assert models[0].default_reasoning_level == ReasoningLevel.MEDIUM

    async def test_empty_without_agent_read_scope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        role = SimpleNamespace(
            scopes=frozenset({"workflow:read"}),
            workspace_id=uuid.uuid4(),
        )

        def _fail(_role: Any) -> Any:  # pragma: no cover - must not be called
            raise AssertionError("must not read models without agent:read")

        monkeypatch.setattr(
            "tracecat.agent.authoring_context.AgentModelAccessService.with_session",
            _fail,
        )

        assert await build_enabled_models(role=role) == []  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    async def test_empty_without_workspace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        role = SimpleNamespace(
            scopes=frozenset({"agent:read"}),
            workspace_id=None,
        )

        def _fail(_role: Any) -> Any:  # pragma: no cover - must not be called
            raise AssertionError("must not read models without a workspace")

        monkeypatch.setattr(
            "tracecat.agent.authoring_context.AgentModelAccessService.with_session",
            _fail,
        )

        assert await build_enabled_models(role=role) == []  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


class TestComputeAttributedUserScopes:
    """Service roles with an attributed user resolve that user's real scopes."""

    async def test_none_for_user_role(self) -> None:
        from tracecat.auth.credentials import compute_attributed_user_scopes
        from tracecat.auth.types import Role

        role = Role(
            type="user",
            service_id="tracecat-api",
            user_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
        )
        assert await compute_attributed_user_scopes(role) is None

    async def test_none_for_unattributed_service_role(self) -> None:
        from tracecat.auth.credentials import compute_attributed_user_scopes
        from tracecat.auth.types import Role

        role = Role(
            type="service",
            service_id="tracecat-executor",
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
        )
        assert await compute_attributed_user_scopes(role) is None

    async def test_resolves_user_scopes_for_attributed_service_role(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tracecat.auth import credentials
        from tracecat.auth.types import Role

        user_id = uuid.uuid4()
        org_id = uuid.uuid4()
        ws_id = uuid.uuid4()
        role = Role(
            type="service",
            service_id="tracecat-executor",
            user_id=user_id,
            organization_id=org_id,
            workspace_id=ws_id,
        )

        async def _fake_scopes(
            uid: uuid.UUID, oid: uuid.UUID, wid: uuid.UUID | None
        ) -> frozenset[str]:
            assert (uid, oid, wid) == (user_id, org_id, ws_id)
            return frozenset({"workflow:read"})

        monkeypatch.setattr(
            credentials, "_compute_effective_scopes_cached", _fake_scopes
        )

        scopes = await credentials.compute_attributed_user_scopes(role)
        assert scopes == frozenset({"workflow:read"})


class TestAuthoringContextRouteCallerScoping:
    """The internal authoring-context route gates inventory by the real caller.

    The route authenticates the executor service principal (whose allowlist
    includes secret:read/integration:read/variable:read), so the builders must
    be handed a role narrowed to the attributed chat user's scopes.
    """

    @staticmethod
    def _executor_role() -> Any:
        from tracecat.auth.types import Role

        return Role(
            type="service",
            service_id="tracecat-executor",
            user_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            scopes=frozenset(
                {"workflow:read", "secret:read", "integration:read", "variable:read"}
            ),
        )

    async def _call_route(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        role: Any,
        attributed_scopes: frozenset[str] | None,
    ) -> dict[str, frozenset[str]]:
        from tracecat.contexts import ctx_role
        from tracecat.mcp.schemas import WorkflowAuthoringContextRequest
        from tracecat.workflow.executions import internal_router

        seen: dict[str, frozenset[str]] = {}

        async def _fake_attributed(_role: Any) -> frozenset[str] | None:
            return attributed_scopes

        async def _fake_actions(*, role: Any, **_kwargs: Any) -> list[Any]:
            seen["actions"] = role.scopes
            return []

        def _capture(key: str) -> Any:
            async def _fake(*, role: Any, session: Any = None) -> list[Any]:
                seen[key] = role.scopes
                return []

            return _fake

        monkeypatch.setattr(
            internal_router, "compute_attributed_user_scopes", _fake_attributed
        )
        monkeypatch.setattr(internal_router, "build_action_contexts", _fake_actions)
        monkeypatch.setattr(
            internal_router, "build_variable_hints", _capture("variable_hints")
        )
        monkeypatch.setattr(
            internal_router, "build_secret_hints", _capture("secret_hints")
        )
        monkeypatch.setattr(
            internal_router, "build_enabled_models", _capture("enabled_models")
        )

        token = ctx_role.set(role)
        try:
            await internal_router.get_authoring_context(
                role=role,
                session=None,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
                params=WorkflowAuthoringContextRequest(),
            )
        finally:
            ctx_role.reset(token)
        return seen

    async def test_narrows_builders_to_attributed_user_scopes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        role = self._executor_role()
        user_scopes = frozenset({"workflow:read"})

        seen = await self._call_route(
            monkeypatch, role=role, attributed_scopes=user_scopes
        )

        assert seen == {
            "actions": user_scopes,
            "variable_hints": user_scopes,
            "secret_hints": user_scopes,
            "enabled_models": user_scopes,
        }

    async def test_unattributed_calls_keep_service_scopes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        role = self._executor_role()

        seen = await self._call_route(monkeypatch, role=role, attributed_scopes=None)

        assert seen == {
            "actions": role.scopes,
            "variable_hints": role.scopes,
            "secret_hints": role.scopes,
            "enabled_models": role.scopes,
        }


class TestListUnconfiguredActions:
    """``list_unconfigured_actions`` names actions missing required credentials."""

    async def test_lists_only_actions_missing_required_credentials(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        role = SimpleNamespace(scopes=frozenset({"secret:read"}))
        entries = [
            (SimpleNamespace(namespace="core", name="http_request"), "tracecat"),
            (SimpleNamespace(namespace="tools.acme", name="ready"), "tracecat"),
            (SimpleNamespace(namespace="tools.acme", name="missing"), "tracecat"),
            (SimpleNamespace(namespace="tools.acme", name="oauth_only"), "tracecat"),
        ]
        oauth_grant = RegistryOAuthSecret(
            provider_id="acme", grant_type="client_credentials", optional=True
        )
        inherited_cert = RegistrySecret(name="ca_cert", keys=["CERT"], optional=True)
        secrets_by_action = {
            "core.http_request": [],
            "tools.acme.ready": [RegistrySecret(name="acme", keys=["TOKEN"])],
            "tools.acme.missing": [RegistrySecret(name="other", keys=["TOKEN"])],
            "tools.acme.oauth_only": [oauth_grant, inherited_cert],
        }
        own_secrets_by_action = {
            **secrets_by_action,
            "tools.acme.oauth_only": [oauth_grant],
        }

        class _RegistryService:
            async def list_actions_from_index(self) -> list[Any]:
                return entries

            async def get_actions_from_index(
                self, action_names: list[str]
            ) -> dict[str, Any]:
                return {
                    name: SimpleNamespace(
                        manifest=SimpleNamespace(
                            actions={
                                name: SimpleNamespace(
                                    secrets=own_secrets_by_action[name]
                                )
                            }
                        )
                    )
                    for name in action_names
                }

            @staticmethod
            def aggregate_secrets_from_manifest(
                manifest: Any, action_name: str
            ) -> list[Any]:
                return secrets_by_action[action_name]

        async def _secret_inventory(*_args: Any, **_kwargs: Any):
            return {"acme": {"TOKEN"}, "ca_cert": {"CERT"}}

        async def _oauth_inventory(*_args: Any, **_kwargs: Any):
            return set()

        monkeypatch.setattr(
            "tracecat.agent.authoring_context.RegistryActionsService",
            SimpleNamespace(
                with_session=lambda role, session=None: _AsyncContext(
                    _RegistryService()
                ),
                aggregate_secrets_from_manifest=_RegistryService.aggregate_secrets_from_manifest,
            ),
        )
        monkeypatch.setattr(
            "tracecat.agent.authoring_context.load_secret_inventory",
            _secret_inventory,
        )
        monkeypatch.setattr(
            "tracecat.agent.authoring_context.load_oauth_inventory",
            _oauth_inventory,
        )

        assert await list_unconfigured_actions(role=role) == [  # ty: ignore[invalid-argument-type]
            "tools.acme.missing",
            "tools.acme.oauth_only",
        ]


class TestHasCredentialAlternative:
    """Actions offering only optional OAuth grants need one credential set up."""

    _GRANTS: list[ActionRequirementPayload] = [
        {
            "type": "oauth",
            "name": "acme_oauth",
            "provider_id": "acme",
            "grant_type": "authorization_code",
            "optional": True,
        },
        {
            "type": "oauth",
            "name": "acme_oauth",
            "provider_id": "acme",
            "grant_type": "client_credentials",
            "optional": True,
        },
        {
            "type": "secret",
            "name": "acme_service_account",
            "required_keys": ["ACME_KEY"],
            "optional_keys": [],
            "optional": True,
        },
    ]

    def test_none_set_up(self) -> None:
        assert not has_credential_alternative(self._GRANTS, {}, set())

    def test_connected_grant(self) -> None:
        connected = {
            ProviderKey(id="acme", grant_type=OAuthGrantType.CLIENT_CREDENTIALS)
        }
        assert has_credential_alternative(self._GRANTS, {}, connected)

    def test_alternative_secret(self) -> None:
        inventory = {"acme_service_account": {"ACME_KEY"}}
        assert has_credential_alternative(self._GRANTS, inventory, set())

    def test_secret_missing_required_key(self) -> None:
        inventory = {"acme_service_account": {"OTHER"}}
        assert not has_credential_alternative(self._GRANTS, inventory, set())

    def test_actions_without_optional_only_grants_pass(self) -> None:
        optional_secret: list[ActionRequirementPayload] = [
            {
                "type": "secret",
                "name": "mtls",
                "required_keys": ["CERT"],
                "optional_keys": [],
                "optional": True,
            }
        ]
        assert has_credential_alternative(optional_secret, {}, set())
        required_grant: list[ActionRequirementPayload] = [
            {
                "type": "oauth",
                "name": "acme_oauth",
                "provider_id": "acme",
                "grant_type": "authorization_code",
                "optional": False,
            }
        ]
        assert has_credential_alternative(required_grant, {}, set())
