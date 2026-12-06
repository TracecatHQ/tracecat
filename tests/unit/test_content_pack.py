"""Content pack: manifest checks, status computation and the run-time gate."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from fastapi import HTTPException

from tracecat import config
from tracecat.agent.preset.schemas import AgentPresetCreate
from tracecat.agent.preset.tool_policy import resolve_tool_policy
from tracecat.agent.preset.types import PresetToolInputs
from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.agent.types import AgentConfig, apply_preset_overrides
from tracecat.agent.workflow_config import (
    agent_config_from_payload,
    agent_config_to_payload,
)
from tracecat.auth.types import Role
from tracecat.content_pack import gate as gate_module
from tracecat.content_pack import router as pack_router
from tracecat.content_pack import service as pack_service_module
from tracecat.content_pack.evaluate import (
    evaluate_connection,
    evaluate_content_pack,
    stripped_skill_tool_args,
)
from tracecat.content_pack.gate import (
    BuiltinAgentUnavailableError,
    content_pack_stripped_tool_args,
    gate_resolved_skills,
    inactive_builtin_skill_connections,
)
from tracecat.content_pack.manifest import (
    ContentPackManifestError,
    load_manifest,
    skill_tools,
    validate_manifest,
)
from tracecat.content_pack.schemas import InstallStatusRead, ModelStatusRead
from tracecat.content_pack.service import (
    ContentPackDisabledError,
    ContentPackService,
)
from tracecat.content_pack.types import (
    ConnectionFacts,
    ConnectionStatus,
    ContentPackManifest,
    ModelUnavailableReason,
    OAuthAuth,
    SecretAuth,
)
from tracecat.exceptions import TracecatConflictError, TracecatValidationError

TEMPLATES_DIR = (
    Path(__file__).resolve().parents[2]
    / "packages/tracecat-registry/tracecat_registry/templates"
)

READY_MODEL = ModelStatusRead(ready=True, model_name="m", model_provider="p")
NOT_INSTALLED = InstallStatusRead(installed=False)


def _facts(
    *,
    secrets: dict[str, set[str]] | None = None,
    oauth: set[str] | None = None,
    variables: dict[str, set[str]] | None = None,
) -> ConnectionFacts:
    return ConnectionFacts(
        populated_secret_keys={k: frozenset(v) for k, v in (secrets or {}).items()},
        connected_oauth_providers=frozenset(oauth or set()),
        set_variable_keys={k: frozenset(v) for k, v in (variables or {}).items()},
    )


def _connection(manifest: ContentPackManifest, connection_id: str):
    return next(c for c in manifest.connections if c.id == connection_id)


def _template_index() -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for path in TEMPLATES_DIR.rglob("*.yml"):
        definition = (yaml.safe_load(path.read_text()) or {}).get("definition") or {}
        if "namespace" in definition and "name" in definition:
            index[f"{definition['namespace']}.{definition['name']}"] = definition
    return index


# === Manifest checks (the bundle's CI) ===


def test_shipped_manifest_is_valid() -> None:
    manifest = load_manifest()
    validate_manifest(manifest)
    assert manifest.connections
    assert manifest.agents
    for agent in manifest.agents:
        assert agent.starter_prompt.strip()
    bundle = _bundle(_facts())
    assert {a.slug: a.starter_prompt for a in bundle.agents} == {
        a.slug: a.starter_prompt for a in manifest.agents
    }


def test_validate_manifest_rejects_duplicates_and_empty_required_slots() -> None:
    manifest = load_manifest()
    dup_categories = manifest.model_copy(
        update={"categories": [*manifest.categories, manifest.categories[0]]}
    )
    with pytest.raises(ContentPackManifestError, match="duplicate id"):
        validate_manifest(dup_categories, check_skills=False)

    empty_siem_skills = manifest.model_copy(
        update={"skills": [s for s in manifest.skills if s.category != "siem"]}
    )
    with pytest.raises(
        ContentPackManifestError, match="required slot category 'siem' has no skills"
    ):
        validate_manifest(empty_siem_skills, check_skills=False)


def test_skill_tools_exist_and_use_only_their_connection() -> None:
    """Each builtin skill's tools exist and need only its own connection."""
    manifest = load_manifest()
    templates = _template_index()
    for skill in manifest.skills:
        connection = _connection(manifest, skill.connection)
        secret_names = {a.secret for a in connection.auth if isinstance(a, SecretAuth)}
        providers = {a.provider_id for a in connection.auth if isinstance(a, OAuthAuth)}
        for tool in skill_tools(skill):
            assert tool in templates, f"{skill.slug}: unknown tool {tool}"
            for secret in templates[tool].get("secrets") or []:
                if secret.get("type") == "oauth":
                    assert secret["provider_id"] in providers, (skill.slug, tool)
                else:
                    assert secret["name"] in secret_names, (skill.slug, tool)


def test_manifest_rejects_bad_references() -> None:
    manifest = load_manifest()
    broken = manifest.model_copy(
        update={
            "agents": [
                agent.model_copy(update={"slug": "detection-agent"})
                for agent in manifest.agents
            ]
        }
    )
    with pytest.raises(ContentPackManifestError, match="slug needs"):
        validate_manifest(broken)


# === Connections ===


def test_connection_needs_populated_keys_and_required_settings() -> None:
    splunk = _connection(load_manifest(), "splunk")

    nothing = evaluate_connection(splunk, _facts())
    assert nothing.status == ConnectionStatus.NOT_CONNECTED

    # An imported placeholder secret with no values is saved but not connected.
    placeholder = evaluate_connection(splunk, _facts(secrets={"splunk": set()}))
    assert placeholder.status == ConnectionStatus.INCOMPLETE
    assert placeholder.auth[0].missing_keys == ["SPLUNK_API_KEY"]

    no_url = evaluate_connection(splunk, _facts(secrets={"splunk": {"SPLUNK_API_KEY"}}))
    assert no_url.status == ConnectionStatus.INCOMPLETE

    connected = evaluate_connection(
        splunk,
        _facts(
            secrets={"splunk": {"SPLUNK_API_KEY"}},
            variables={"splunk": {"base_url"}},
        ),
    )
    assert connected.status == ConnectionStatus.CONNECTED


def test_any_auth_alternative_connects() -> None:
    jira = _connection(load_manifest(), "jira")
    via_oauth = evaluate_connection(
        jira, _facts(oauth={"atlassian"}, variables={"jira": {"base_url"}})
    )
    assert via_oauth.status == ConnectionStatus.CONNECTED

    half_token = evaluate_connection(
        jira,
        _facts(secrets={"jira": {"JIRA_USEREMAIL"}}, variables={"jira": {"base_url"}}),
    )
    assert half_token.status == ConnectionStatus.INCOMPLETE


def test_optional_setting_does_not_gate() -> None:
    crowdstrike = _connection(load_manifest(), "crowdstrike")
    status = evaluate_connection(
        crowdstrike,
        _facts(
            secrets={
                "crowdstrike": {"CROWDSTRIKE_CLIENT_ID", "CROWDSTRIKE_CLIENT_SECRET"}
            }
        ),
    )
    assert status.status == ConnectionStatus.CONNECTED


# === Agents ===


def _installed_all() -> InstallStatusRead:
    manifest = load_manifest()
    return InstallStatusRead(
        installed=True,
        agent_ids={agent.slug: uuid.uuid4() for agent in manifest.agents},
        skill_ids={skill.slug: uuid.uuid4() for skill in manifest.skills},
        table_ids={table.name: uuid.uuid4() for table in manifest.tables},
    )


def _bundle(
    facts: ConnectionFacts,
    model: ModelStatusRead = READY_MODEL,
    install: InstallStatusRead | None = None,
):
    return evaluate_content_pack(
        load_manifest(),
        facts,
        model=model,
        install=_installed_all() if install is None else install,
    )


def _agent(bundle, slug: str):
    return next(agent for agent in bundle.agents if agent.slug == slug)


JIRA_SECRETS = {"jira": {"JIRA_USEREMAIL", "JIRA_API_TOKEN"}}
CROWDSTRIKE_SECRETS = {
    "crowdstrike": {"CROWDSTRIKE_CLIENT_ID", "CROWDSTRIKE_CLIENT_SECRET"}
}


def test_optional_slot_alone_does_not_make_agent_ready() -> None:
    bundle = _bundle(_facts(secrets=JIRA_SECRETS, variables={"jira": {"base_url"}}))
    triage = _agent(bundle, "tc-endpoint-triage-agent")
    assert not triage.ready
    assert triage.missing_slots == ["edr"]
    edr = next(slot for slot in triage.slots if slot.category == "edr")
    assert edr.connections == ["CrowdStrike Falcon", "SentinelOne"]


def test_required_slot_makes_agent_ready_without_optional() -> None:
    bundle = _bundle(_facts(secrets=CROWDSTRIKE_SECRETS))
    triage = _agent(bundle, "tc-endpoint-triage-agent")
    assert triage.installed
    assert triage.ready
    assert not _agent(bundle, "tc-detection-agent").ready


def test_uninstalled_agent_is_never_ready() -> None:
    bundle = _bundle(
        _facts(secrets=CROWDSTRIKE_SECRETS),
        model=READY_MODEL,
        install=NOT_INSTALLED,
    )
    triage = _agent(bundle, "tc-endpoint-triage-agent")
    assert not triage.installed
    assert not triage.ready
    assert triage.missing_slots == []
    assert not triage.needs_model


def test_agents_need_the_default_model() -> None:
    bundle = _bundle(
        _facts(secrets=CROWDSTRIKE_SECRETS),
        model=ModelStatusRead(ready=False, reason=ModelUnavailableReason.NO_DEFAULT),
    )
    triage = _agent(bundle, "tc-endpoint-triage-agent")
    assert not triage.ready
    assert triage.needs_model
    assert triage.missing_slots == []


def test_tables_are_always_present() -> None:
    bundle = _bundle(_facts())
    assert {table.name for table in bundle.tables} == {"tc_devices", "tc_users"}


# === Run-time gate ===


def _ref(name: str) -> ResolvedSkillRef:
    return ResolvedSkillRef(
        skill_id=uuid.uuid4(),
        skill_name=name,
        skill_version_id=uuid.uuid4(),
        manifest_sha256="0" * 64,
    )


@pytest.fixture
def workspace_role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )


@pytest.fixture
def facts_with(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    def _set(facts: ConnectionFacts) -> list[str]:
        async def _connection_facts(
            self, *, environment: str = "default"
        ) -> ConnectionFacts:
            calls.append(environment)
            return facts

        monkeypatch.setattr(
            gate_module.ContentPackFactsService,
            "connection_facts",
            _connection_facts,
        )
        return calls

    return _set


@pytest.mark.anyio
async def test_gate_skips_presets_without_builtin_parts(
    facts_with, workspace_role: Role
) -> None:
    calls = facts_with(_facts())
    refs = [_ref("my-custom-skill")]
    result = await gate_resolved_skills(
        session=cast(Any, None),
        role=workspace_role,
        preset_slug="my-agent",
        resolved_skills=refs,
    )
    assert result == refs
    assert calls == []


@pytest.mark.anyio
async def test_gate_hides_inactive_builtin_skills_on_custom_agents(
    facts_with, workspace_role: Role
) -> None:
    facts_with(_facts(secrets=CROWDSTRIKE_SECRETS))
    refs = [_ref("tc-edr-crowdstrike"), _ref("tc-edr-sentinel-one"), _ref("mine")]
    result = await gate_resolved_skills(
        session=cast(Any, None),
        role=workspace_role,
        preset_slug="my-copy-of-triage",
        resolved_skills=refs,
    )
    assert [ref.skill_name for ref in result] == [
        "tc-edr-crowdstrike",
        "mine",
    ]


@pytest.mark.anyio
async def test_gate_refuses_unavailable_builtin_agent(
    facts_with, workspace_role: Role
) -> None:
    facts_with(_facts(secrets=JIRA_SECRETS, variables={"jira": {"base_url"}}))
    with pytest.raises(BuiltinAgentUnavailableError) as exc_info:
        await gate_resolved_skills(
            session=cast(Any, None),
            role=workspace_role,
            preset_slug="tc-endpoint-triage-agent",
            resolved_skills=[_ref("tc-edr-crowdstrike"), _ref("tc-ticketing-jira")],
        )
    assert str(exc_info.value) == (
        "Endpoint triage agent is unavailable: "
        "connect CrowdStrike Falcon or SentinelOne to use it"
    )
    detail = exc_info.value.detail
    assert detail is not None
    assert detail["code"] == "builtin_agent_unavailable"
    assert detail["missing_slots"] == {"edr": ["CrowdStrike Falcon", "SentinelOne"]}


@pytest.mark.anyio
async def test_inactive_builtin_skill_tools_report_missing_vendor_in_tool_policy(
    facts_with, workspace_role: Role
) -> None:
    """Identity agent with Okta connected and Jira missing marks Jira tools 'needs Jira'."""
    from types import SimpleNamespace

    facts_with(
        _facts(
            secrets={"okta": {"OKTA_API_TOKEN"}},
            variables={"okta": {"base_url"}},
        )
    )
    inactive_vendors = await inactive_builtin_skill_connections(
        cast(Any, None),
        workspace_role,
        skill_names=["tc-identity-okta", "tc-ticketing-jira"],
    )
    assert inactive_vendors == {"tc-ticketing-jira": "Jira"}

    manifest = load_manifest()
    jira_skill = next(s for s in manifest.skills if s.slug == "tc-ticketing-jira")
    okta_skill = next(s for s in manifest.skills if s.slug == "tc-identity-okta")
    jira_tools = set(skill_tools(jira_skill))
    okta_tools = set(skill_tools(okta_skill))

    okta_version_id = uuid.uuid4()
    jira_version_id = uuid.uuid4()
    versions: Any = {
        okta_version_id: SimpleNamespace(
            skill_id=uuid.uuid4(),
            name="tc-identity-okta",
            tools=[SimpleNamespace(tool_id=t) for t in sorted(okta_tools)],
            mcp_tools=[],
        ),
        jira_version_id: SimpleNamespace(
            skill_id=uuid.uuid4(),
            name="tc-ticketing-jira",
            tools=[SimpleNamespace(tool_id=t) for t in sorted(jira_tools)],
            mcp_tools=[],
        ),
    }

    policy = resolve_tool_policy(
        PresetToolInputs(
            key=uuid.uuid4(),
            actions=(),
            namespaces=(),
            mcp_integrations=(),
            tool_approvals={},
            skill_version_ids=(okta_version_id, jira_version_id),
        ),
        versions=versions,
        integrations={},
        inactive_skill_vendors=inactive_vendors,
    )

    # All tools stay listed in skill_actions; only Jira tools carry the missing vendor.
    assert jira_tools.issubset(set(policy.skill_actions))
    assert okta_tools.issubset(set(policy.skill_actions))
    assert policy.inactive_skill_actions == dict.fromkeys(jira_tools, "Jira")
    assert len(policy.inactive_skill_actions) == 3

    # Non-builtin skills cost no facts queries.
    calls = facts_with(_facts())
    before = len(calls)
    assert (
        await inactive_builtin_skill_connections(
            cast(Any, None), workspace_role, skill_names=["my-custom-skill"]
        )
        == {}
    )
    assert len(calls) == before


# === Install & router error mapping ===


@pytest.mark.anyio
async def test_install_creates_builtin_agents_inheriting_default_model_without_org_default(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    from types import SimpleNamespace

    created_presets: list[AgentPresetCreate] = []
    uploaded_skills: list[str] = []
    published_skill_ids: list[uuid.UUID] = []
    created_tables: list[str] = []

    class _FakeSkillService:
        def __init__(self, session: Any, role: Any) -> None:
            pass

        async def upload_skill(self, params: Any) -> Any:
            uploaded_skills.append(params.name)
            return SimpleNamespace(id=uuid.uuid4(), slug=params.name)

        async def publish_skill(self, skill_id: uuid.UUID) -> None:
            published_skill_ids.append(skill_id)

    class _FakePresetService:
        def __init__(self, session: Any, role: Any) -> None:
            pass

        async def create_preset(self, params: AgentPresetCreate) -> None:
            created_presets.append(params)

    class _FakeTablesService:
        def __init__(self, session: Any, role: Any) -> None:
            pass

        async def create_table(self, params: Any) -> None:
            created_tables.append(params.name)

    svc = ContentPackService(cast(Any, None), role=workspace_role)

    async def _empty_ids(_names: Any) -> dict[str, uuid.UUID]:
        return {}

    async def _empty_skill_rows(
        _names: Any,
    ) -> dict[str, tuple[uuid.UUID, uuid.UUID | None]]:
        return {}

    async def _fake_status() -> Any:
        return evaluate_content_pack(
            load_manifest(),
            _facts(),
            model=ModelStatusRead(
                ready=False, reason=ModelUnavailableReason.NO_DEFAULT
            ),
            install=InstallStatusRead(installed=True),
        )

    monkeypatch.setattr(pack_service_module, "SkillService", _FakeSkillService)
    monkeypatch.setattr(pack_service_module, "AgentPresetService", _FakePresetService)
    monkeypatch.setattr(pack_service_module, "TablesService", _FakeTablesService)
    monkeypatch.setattr(svc, "_existing_skill_rows", _empty_skill_rows)
    monkeypatch.setattr(svc, "_existing_preset_ids", _empty_ids)
    monkeypatch.setattr(svc, "_existing_table_ids", _empty_ids)
    monkeypatch.setattr(svc, "get_status", _fake_status)

    result = await svc.install()

    manifest = load_manifest()
    assert result.install.installed is True
    assert result.model.reason == ModelUnavailableReason.NO_DEFAULT
    assert uploaded_skills == [skill.slug for skill in manifest.skills]
    assert len(published_skill_ids) == len(manifest.skills)
    assert len(created_presets) == len(manifest.agents)
    for preset in created_presets:
        assert preset.inherit_default_model is True
        assert preset.model_name is None
        assert preset.model_provider is None
        assert preset.catalog_id is None
        assert preset.skills
        assert all(binding.skill_id in published_skill_ids for binding in preset.skills)
    assert set(created_tables) == {"tc_devices", "tc_users"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "expected_status", "expected_code"),
    [
        (
            "validation",
            400,
            "invalid_bundle_state",
        ),
        (
            "conflict",
            409,
            "already_exists",
        ),
    ],
)
async def test_install_route_maps_tracecat_errors_to_4xx(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
    error: str,
    expected_status: int,
    expected_code: str,
) -> None:
    exc: Exception = (
        TracecatValidationError("Cannot install bundle", detail={"code": expected_code})
        if error == "validation"
        else TracecatConflictError(
            "Bundle resource conflict", detail={"code": expected_code}
        )
    )

    async def _failing_install(self: Any) -> Any:
        raise exc

    monkeypatch.setattr(pack_router.ContentPackService, "install", _failing_install)
    scoped_role = workspace_role.model_copy(
        update={"scopes": frozenset({"agent:create", "agent:update", "table:create"})}
    )

    with pytest.raises(HTTPException) as http_exc:
        await pack_router.install_content_pack(
            role=scoped_role, session=cast(Any, None)
        )

    assert http_exc.value.status_code == expected_status
    assert http_exc.value.detail == {
        "code": expected_code,
        "message": str(exc),
    }


# === Auto-install & OSS-only multi-tenant gate ===


@pytest.mark.anyio
async def test_auto_install_runs_once_on_first_get_for_oss_workspace(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    installed = False
    install_calls = 0

    async def _has_resources(self: Any, _manifest: Any) -> bool:
        return installed

    async def _install_all(self: Any, _manifest: Any) -> None:
        nonlocal installed, install_calls
        install_calls += 1
        installed = True

    async def _get_status(self: Any) -> Any:
        return evaluate_content_pack(
            load_manifest(),
            _facts(),
            model=ModelStatusRead(
                ready=False, reason=ModelUnavailableReason.NO_DEFAULT
            ),
            install=_installed_all() if installed else NOT_INSTALLED,
        )

    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "_has_installed_pack_resources",
        _has_resources,
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "_install_all",
        _install_all,
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "get_status",
        _get_status,
    )
    scoped_role = workspace_role.model_copy(
        update={
            "scopes": frozenset(
                {"agent:read", "agent:create", "agent:update", "table:create"}
            )
        }
    )

    first = await pack_router.get_content_pack(
        role=scoped_role, session=cast(Any, None)
    )
    second = await pack_router.get_content_pack(
        role=scoped_role, session=cast(Any, None)
    )

    assert install_calls == 1
    assert first.install.installed is True
    assert second.install.installed is True
    assert all(agent.installed for agent in first.agents)


@pytest.mark.anyio
async def test_auto_install_skips_when_caller_lacks_create_scopes(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    install_calls = 0

    async def _install_all(self: Any, _manifest: Any) -> None:
        nonlocal install_calls
        install_calls += 1

    read_only_role = workspace_role.model_copy(
        update={"scopes": frozenset({"agent:read"})}
    )
    svc = ContentPackService(cast(Any, None), role=read_only_role)
    monkeypatch.setattr(svc, "_install_all", _install_all)

    ran = await svc.ensure_auto_installed()

    assert ran is False
    assert install_calls == 0


@pytest.mark.anyio
async def test_auto_install_does_not_resurrect_previously_installed_resources(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    install_calls = 0

    async def _has_resources(_manifest: Any) -> bool:
        # Simulates a soft-deleted builtin AgentPreset or existing table row.
        return True

    async def _install_all(_manifest: Any) -> None:
        nonlocal install_calls
        install_calls += 1

    scoped_role = workspace_role.model_copy(
        update={
            "scopes": frozenset(
                {"agent:read", "agent:create", "agent:update", "table:create"}
            )
        }
    )
    svc = ContentPackService(cast(Any, None), role=scoped_role)
    monkeypatch.setattr(svc, "_has_installed_pack_resources", _has_resources)
    monkeypatch.setattr(svc, "_install_all", _install_all)

    ran = await svc.ensure_auto_installed()

    assert ran is False
    assert install_calls == 0


@pytest.mark.anyio
async def test_multi_tenant_disables_auto_install_and_install_route_but_keeps_runtime_gate(
    monkeypatch: pytest.MonkeyPatch,
    facts_with,
    workspace_role: Role,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    install_calls = 0

    async def _install_all(self: Any, _manifest: Any) -> None:
        nonlocal install_calls
        install_calls += 1

    async def _get_status(self: Any) -> Any:
        return evaluate_content_pack(
            load_manifest(),
            _facts(secrets=CROWDSTRIKE_SECRETS),
            model=READY_MODEL,
            install=NOT_INSTALLED,
        )

    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "_install_all",
        _install_all,
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "get_status",
        _get_status,
    )
    scoped_role = workspace_role.model_copy(
        update={
            "scopes": frozenset(
                {"agent:read", "agent:create", "agent:update", "table:create"}
            )
        }
    )

    # 1. GET /content-pack skips auto-install and never reports uninstalled agents ready.
    status_read = await pack_router.get_content_pack(
        role=scoped_role, session=cast(Any, None)
    )
    assert install_calls == 0
    assert status_read.install.installed is False
    assert all(not agent.installed and not agent.ready for agent in status_read.agents)

    # 2. Direct service.install() refuses on multi-tenant.
    svc = ContentPackService(cast(Any, None), role=scoped_role)
    with pytest.raises(ContentPackDisabledError):
        await svc.install()
    assert install_calls == 0

    # 3. POST /content-pack/installation returns 403 Forbidden.
    with pytest.raises(HTTPException) as http_exc:
        await pack_router.install_content_pack(
            role=scoped_role, session=cast(Any, None)
        )
    assert http_exc.value.status_code == 403
    detail: Any = http_exc.value.detail
    assert isinstance(detail, dict)
    assert detail["code"] == "content_pack_disabled"

    # 4. Run-time gate stays on in multi-tenant mode.
    facts_with(_facts(secrets=JIRA_SECRETS, variables={"jira": {"base_url"}}))
    with pytest.raises(BuiltinAgentUnavailableError):
        await gate_resolved_skills(
            session=cast(Any, None),
            role=scoped_role,
            preset_slug="tc-endpoint-triage-agent",
            resolved_skills=[_ref("tc-edr-crowdstrike"), _ref("tc-ticketing-jira")],
        )


def test_stripped_skill_tool_args_covers_every_content_pack_skill() -> None:
    manifest = load_manifest()

    for skill in manifest.skills:
        stripped = stripped_skill_tool_args(manifest, [skill.slug])
        tools = skill_tools(skill)
        assert tools, f"{skill.slug} must declare tools"
        assert set(stripped) == set(tools)
        for tool_id, arg_names in stripped.items():
            assert "base_url" in arg_names, f"{tool_id} missing base_url strip"

    assert stripped_skill_tool_args(manifest, ["custom-team-skill"]) == {}
    assert content_pack_stripped_tool_args(
        resolved_skills=[_ref("custom-team-skill"), _ref("tc-identity-okta")],
    )["tools.okta.get_user"] == ["base_url"]


def test_workflow_config_and_preset_overrides_preserve_stripped_tool_args() -> None:
    config_in = AgentConfig(
        model_name="claude-sonnet-4-5",
        model_provider="anthropic",
        actions=["tools.okta.get_user", "tools.okta.list_users"],
        stripped_tool_args={
            "tools.okta.get_user": ["base_url"],
            "tools.okta.list_users": ["base_url"],
        },
    )
    payload = agent_config_to_payload(config_in)
    round_tripped = agent_config_from_payload(payload)
    assert round_tripped.stripped_tool_args == config_in.stripped_tool_args

    narrowed = apply_preset_overrides(
        round_tripped,
        AgentConfig(
            model_name="claude-sonnet-4-5",
            model_provider="anthropic",
            actions=["tools.okta.get_user"],
        ),
    )
    assert narrowed.stripped_tool_args == {"tools.okta.get_user": ["base_url"]}


def test_deleted_skill_marks_installed_agent_not_ready() -> None:
    manifest = load_manifest()
    bundle = evaluate_content_pack(
        manifest,
        _facts(
            secrets={"okta": {"OKTA_API_TOKEN"}},
            variables={"okta": {"base_url"}},
        ),
        model=READY_MODEL,
        install=InstallStatusRead(
            installed=False,
            agent_ids={"tc-identity-agent": uuid.uuid4()},
            skill_ids={},
            table_ids={table.name: uuid.uuid4() for table in manifest.tables},
        ),
    )
    identity = _agent(bundle, "tc-identity-agent")
    assert identity.installed is True
    assert identity.ready is False
    assert identity.missing_slots == ["identity"]


def test_detached_skill_binding_marks_installed_agent_not_ready() -> None:
    manifest = load_manifest()
    bundle = evaluate_content_pack(
        manifest,
        _facts(
            secrets={"okta": {"OKTA_API_TOKEN"}},
            variables={"okta": {"base_url"}},
        ),
        model=READY_MODEL,
        install=_installed_all(),
        agent_bound_skills={"tc-identity-agent": frozenset({"tc-ticketing-jira"})},
    )
    identity = _agent(bundle, "tc-identity-agent")
    assert identity.installed is True
    assert identity.ready is False
    assert identity.missing_slots == ["identity"]


@pytest.mark.anyio
async def test_gate_forwards_run_environment_to_facts(
    facts_with, workspace_role: Role
) -> None:
    calls = facts_with(
        _facts(
            secrets={"okta": {"OKTA_API_TOKEN"}},
            variables={"okta": {"base_url"}},
        )
    )
    refs = [_ref("tc-identity-okta")]
    visible = await gate_resolved_skills(
        session=cast(Any, None),
        role=workspace_role,
        preset_slug="tc-identity-agent",
        resolved_skills=refs,
        environment="production",
    )
    assert visible == refs
    assert calls[-1] == "production"


@pytest.mark.anyio
async def test_install_never_publishes_or_binds_preexisting_unpublished_skill_draft(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    from types import SimpleNamespace

    preexisting_draft_id = uuid.uuid4()
    uploaded_skills: list[str] = []
    published_skill_ids: list[uuid.UUID] = []
    created_presets: list[AgentPresetCreate] = []

    class _FakeSkillService:
        def __init__(self, session: Any, role: Any) -> None:
            pass

        async def upload_skill(self, params: Any) -> Any:
            uploaded_skills.append(params.name)
            return SimpleNamespace(id=uuid.uuid4(), slug=params.name)

        async def publish_skill(self, skill_id: uuid.UUID) -> None:
            published_skill_ids.append(skill_id)

    class _FakePresetService:
        def __init__(self, session: Any, role: Any) -> None:
            pass

        async def create_preset(self, params: AgentPresetCreate) -> None:
            created_presets.append(params)

    class _FakeTablesService:
        def __init__(self, session: Any, role: Any) -> None:
            pass

        async def create_table(self, params: Any) -> None:
            pass

    svc = ContentPackService(cast(Any, None), role=workspace_role)

    async def _existing_skill_rows(
        _slugs: Any,
    ) -> dict[str, tuple[uuid.UUID, uuid.UUID | None]]:
        return {"tc-identity-okta": (preexisting_draft_id, None)}

    async def _empty_ids(_names: Any) -> dict[str, uuid.UUID]:
        return {}

    async def _fake_status() -> Any:
        return evaluate_content_pack(
            load_manifest(),
            _facts(),
            model=READY_MODEL,
            install=NOT_INSTALLED,
        )

    monkeypatch.setattr(pack_service_module, "SkillService", _FakeSkillService)
    monkeypatch.setattr(pack_service_module, "AgentPresetService", _FakePresetService)
    monkeypatch.setattr(pack_service_module, "TablesService", _FakeTablesService)
    monkeypatch.setattr(svc, "_existing_skill_rows", _existing_skill_rows)
    monkeypatch.setattr(svc, "_existing_preset_ids", _empty_ids)
    monkeypatch.setattr(svc, "_existing_table_ids", _empty_ids)
    monkeypatch.setattr(svc, "get_status", _fake_status)

    await svc.install()

    assert "tc-identity-okta" not in uploaded_skills
    assert preexisting_draft_id not in published_skill_ids
    for preset in created_presets:
        bound_ids = {b.skill_id for b in (preset.skills or [])}
        assert preexisting_draft_id not in bound_ids


@pytest.mark.anyio
async def test_has_installed_pack_resources_uses_with_deleted_and_allows_partial_skill_recovery(
    workspace_role: Role,
) -> None:
    executed_statements: list[Any] = []

    class _EmptyResult:
        def scalar_one_or_none(self) -> None:
            return None

    class _CapturingSession:
        async def execute(self, stmt: Any) -> _EmptyResult:
            executed_statements.append(stmt)
            return _EmptyResult()

    svc = ContentPackService(cast(Any, _CapturingSession()), role=workspace_role)
    has_resources = await svc._has_installed_pack_resources(load_manifest())

    assert has_resources is False
    assert len(executed_statements) == 3
    # Both Skill and AgentPreset tombstone checks must opt out of the soft-delete filter.
    assert executed_statements[0].get_execution_options().get("include_deleted") is True
    assert "deleted_at IS NOT NULL" in str(executed_statements[0])
    assert executed_statements[1].get_execution_options().get("include_deleted") is True


@pytest.mark.anyio
async def test_ensure_auto_installed_skips_when_install_lock_is_busy(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    import contextlib

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    install_calls = 0

    @contextlib.asynccontextmanager
    async def _busy_lock(*, wait: bool):
        assert wait is False
        yield False

    async def _no_resources(_manifest: Any) -> bool:
        return False

    async def _install_all(_manifest: Any) -> None:
        nonlocal install_calls
        install_calls += 1

    scoped_role = workspace_role.model_copy(
        update={
            "scopes": frozenset(
                {"agent:read", "agent:create", "agent:update", "table:create"}
            )
        }
    )
    svc = ContentPackService(cast(Any, None), role=scoped_role)
    monkeypatch.setattr(svc, "_has_installed_pack_resources", _no_resources)
    monkeypatch.setattr(svc, "_install_lock", _busy_lock)
    monkeypatch.setattr(svc, "_install_all", _install_all)

    ran = await svc.ensure_auto_installed()

    assert ran is False
    assert install_calls == 0
