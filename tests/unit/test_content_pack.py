"""Content pack: manifest checks, status computation and the run-time gate."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from fastapi import HTTPException

from tracecat import config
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


def _fake_managed_identities(
    monkeypatch: pytest.MonkeyPatch,
    *,
    preset_identity: str | None = None,
    skill_identities: dict[uuid.UUID, str] | None = None,
) -> None:
    import tracecat.content_pack.gate as gate_module

    async def _lookup(
        _session: Any,
        _workspace_id: uuid.UUID,
        *,
        preset_id: uuid.UUID | None,
        skill_ids: Any,
    ) -> tuple[str | None, dict[uuid.UUID, str]]:
        matched_preset = preset_identity if preset_id is not None else None
        matched_skills = {
            sid: slug
            for sid, slug in (skill_identities or {}).items()
            if sid in skill_ids
        }
        return matched_preset, matched_skills

    monkeypatch.setattr(gate_module, "_managed_content_pack_identities", _lookup)


@pytest.mark.anyio
async def test_gate_skips_presets_without_builtin_parts(
    monkeypatch: pytest.MonkeyPatch, facts_with, workspace_role: Role
) -> None:
    _fake_managed_identities(monkeypatch)
    calls = facts_with(_facts())
    refs = [_ref("my-custom-skill")]
    result = await gate_resolved_skills(
        session=cast(Any, None),
        role=workspace_role,
        preset_id=uuid.uuid4(),
        resolved_skills=refs,
    )
    assert result == refs
    assert calls == []


@pytest.mark.anyio
async def test_gate_ignores_unmanaged_tc_slug_spoof_and_detached_skills(
    monkeypatch: pytest.MonkeyPatch, facts_with, workspace_role: Role
) -> None:
    """Custom presets/detached skills without managed_resource(content_pack) are untouched."""
    _fake_managed_identities(monkeypatch)
    calls = facts_with(_facts())
    # Even if a custom preset/skill happens to carry a tc-* name, without a
    # managed_resource(package='content_pack') row the gate must not hide or refuse it.
    refs = [_ref("tc-edr-crowdstrike"), _ref("edr-crowdstrike-copy")]
    result = await gate_resolved_skills(
        session=cast(Any, None),
        role=workspace_role,
        preset_id=uuid.uuid4(),
        resolved_skills=refs,
    )
    assert result == refs
    assert calls == []


@pytest.mark.anyio
async def test_gate_hides_inactive_builtin_skills_on_custom_agents(
    monkeypatch: pytest.MonkeyPatch, facts_with, workspace_role: Role
) -> None:
    cs_ref = _ref("tc-edr-crowdstrike")
    s1_ref = _ref("tc-edr-sentinel-one")
    custom_ref = _ref("mine")
    _fake_managed_identities(
        monkeypatch,
        preset_identity=None,
        skill_identities={
            cs_ref.skill_id: "tc-edr-crowdstrike",
            s1_ref.skill_id: "tc-edr-sentinel-one",
        },
    )
    facts_with(_facts(secrets=CROWDSTRIKE_SECRETS))
    result = await gate_resolved_skills(
        session=cast(Any, None),
        role=workspace_role,
        preset_id=uuid.uuid4(),
        resolved_skills=[cs_ref, s1_ref, custom_ref],
    )
    assert [ref.skill_name for ref in result] == [
        "tc-edr-crowdstrike",
        "mine",
    ]


@pytest.mark.anyio
async def test_gate_refuses_unavailable_builtin_agent(
    monkeypatch: pytest.MonkeyPatch, facts_with, workspace_role: Role
) -> None:
    cs_ref = _ref("tc-edr-crowdstrike")
    jira_ref = _ref("tc-ticketing-jira")
    _fake_managed_identities(
        monkeypatch,
        preset_identity="tc-endpoint-triage-agent",
        skill_identities={
            cs_ref.skill_id: "tc-edr-crowdstrike",
            jira_ref.skill_id: "tc-ticketing-jira",
        },
    )
    facts_with(_facts(secrets=JIRA_SECRETS, variables={"jira": {"base_url"}}))
    with pytest.raises(BuiltinAgentUnavailableError) as exc_info:
        await gate_resolved_skills(
            session=cast(Any, None),
            role=workspace_role,
            preset_id=uuid.uuid4(),
            resolved_skills=[cs_ref, jira_ref],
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
    monkeypatch: pytest.MonkeyPatch, facts_with, workspace_role: Role
) -> None:
    """Identity agent with Okta connected and Jira missing marks Jira tools 'needs Jira'."""
    from types import SimpleNamespace

    okta_skill_id = uuid.uuid4()
    jira_skill_id = uuid.uuid4()
    detached_skill_id = uuid.uuid4()
    _fake_managed_identities(
        monkeypatch,
        skill_identities={
            okta_skill_id: "tc-identity-okta",
            jira_skill_id: "tc-ticketing-jira",
        },
    )
    facts_with(
        _facts(
            secrets={"okta": {"OKTA_API_TOKEN"}},
            variables={"okta": {"base_url"}},
        )
    )
    inactive_vendors = await inactive_builtin_skill_connections(
        cast(Any, None),
        workspace_role,
        skill_ids=[okta_skill_id, jira_skill_id, detached_skill_id],
    )
    assert inactive_vendors == {jira_skill_id: "Jira"}

    manifest = load_manifest()
    jira_skill = next(s for s in manifest.skills if s.slug == "tc-ticketing-jira")
    okta_skill = next(s for s in manifest.skills if s.slug == "tc-identity-okta")
    jira_tools = set(skill_tools(jira_skill))
    okta_tools = set(skill_tools(okta_skill))

    okta_version_id = uuid.uuid4()
    jira_version_id = uuid.uuid4()
    versions: Any = {
        okta_version_id: SimpleNamespace(
            skill_id=okta_skill_id,
            name="tc-identity-okta",
            tools=[SimpleNamespace(tool_id=t) for t in sorted(okta_tools)],
            mcp_tools=[],
        ),
        jira_version_id: SimpleNamespace(
            skill_id=jira_skill_id,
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

    # Non-builtin / detached skills cost no facts queries.
    calls = facts_with(_facts())
    before = len(calls)
    assert (
        await inactive_builtin_skill_connections(
            cast(Any, None), workspace_role, skill_ids=[detached_skill_id]
        )
        == {}
    )
    assert len(calls) == before


# === Snapshot, writer scopes, SemVer & workspace-sync package scoping ===


def test_build_content_pack_snapshot_and_derived_writer_scopes() -> None:
    from tracecat.content_pack.snapshot import (
        CONTENT_PACK_SOURCE_ID_PREFIX,
        build_content_pack_snapshot,
        content_pack_writer_role,
        content_pack_writer_scopes,
    )
    from tracecat.db.models import Workspace
    from tracecat.workspace_sync.enums import SyncResourceType
    from tracecat.workspace_sync.service import _pull_scopes_for_spec

    manifest = load_manifest()
    snapshot, content_sha = build_content_pack_snapshot(manifest)

    assert len(content_sha) == 64
    assert snapshot.commit_sha == content_sha
    assert len(snapshot.spec.skills) == len(manifest.skills)
    assert len(snapshot.spec.agent_presets) == len(manifest.agents)
    assert len(snapshot.spec.tables) == len(manifest.tables)

    for source_id, skill_spec in snapshot.spec.skills.items():
        assert source_id == f"{CONTENT_PACK_SOURCE_ID_PREFIX}{skill_spec.slug}"
        assert snapshot.paths[SyncResourceType.SKILL][source_id].endswith("skill.yml")
        assert skill_spec.file_contents["SKILL.md"]
    for source_id, preset_spec in snapshot.spec.agent_presets.items():
        assert source_id == f"{CONTENT_PACK_SOURCE_ID_PREFIX}{preset_spec.slug}"
        assert preset_spec.inherit_default_model is True
        assert preset_spec.is_workspace_default is None
        assert preset_spec.model_name is None
        assert preset_spec.model_provider is None
        assert preset_spec.catalog_id is None
        assert preset_spec.skills
        assert snapshot.paths[SyncResourceType.AGENT_PRESET][source_id].endswith(".yml")
    for source_id, table_spec in snapshot.spec.tables.items():
        assert source_id == f"{CONTENT_PACK_SOURCE_ID_PREFIX}{table_spec.name}"
        assert snapshot.paths[SyncResourceType.TABLE][source_id].endswith("table.yml")

    # Writer scopes must cover every scope required by preview & apply and
    # must never leak wildcard, secret, variable, or workspace:update scopes.
    scopes = content_pack_writer_scopes(snapshot.spec)
    required_apply = _pull_scopes_for_spec(snapshot.spec, dry_run=False)
    required_preview = _pull_scopes_for_spec(snapshot.spec, dry_run=True)
    assert required_apply.issubset(scopes)
    assert required_preview.issubset(scopes)
    assert "*" not in scopes
    assert "workspace:update" not in scopes
    assert not any(scope.startswith(("secret:", "variable:")) for scope in scopes)

    ws = Workspace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        name="oss-default",
    )
    role = content_pack_writer_role(ws, snapshot.spec)
    assert role.type == "service"
    assert role.workspace_id == ws.id
    assert role.organization_id == ws.organization_id
    assert role.scopes == scopes


def test_semver_upgrade_ordering_prevents_rolling_deploy_flip_flop() -> None:
    from tracecat.content_pack.service import _needs_upgrade
    from tracecat.content_pack.types import is_newer_version, parse_pack_version

    assert parse_pack_version("0.1.0-alpha.1") < parse_pack_version("0.1.0-alpha.2")
    assert parse_pack_version("0.1.0-alpha.2") < parse_pack_version("0.1.0-beta.1")
    assert parse_pack_version("0.1.0-beta.1") < parse_pack_version("0.1.0")
    assert parse_pack_version("0.1.0") < parse_pack_version("0.2.0")
    assert parse_pack_version("0.2.0") < parse_pack_version("1.0.0")
    assert is_newer_version("0.2.0", "0.1.0") is True
    assert is_newer_version("0.1.0", "0.1.0") is False
    assert is_newer_version("0.1.0", "0.2.0") is False

    # Rolling deploy: old pod (0.1.0) seeing rows already upgraded to 0.2.0 must NOT reconcile.
    assert _needs_upgrade(["0.2.0", "0.2.0"], "0.1.0") is False
    assert _needs_upgrade(["0.1.0", "0.1.0"], "0.1.0") is False
    assert _needs_upgrade(["0.1.0", "0.2.0"], "0.2.0") is True


def test_workspace_sync_service_writer_package_classification(
    workspace_role: Role,
) -> None:
    from tracecat.managed_resources.enums import ManagedResourcePackage
    from tracecat.workspace_sync.adapters.base import (
        CONTENT_PACK_MAPPING_NAMESPACE,
        MANAGED_MAPPING_NAMESPACE,
    )
    from tracecat.workspace_sync.service import WorkspaceSyncService

    rollout_sync = WorkspaceSyncService(
        cast(Any, None), workspace_role, mapping_namespace=MANAGED_MAPPING_NAMESPACE
    )
    pack_sync = WorkspaceSyncService(
        cast(Any, None),
        workspace_role,
        mapping_namespace=CONTENT_PACK_MAPPING_NAMESPACE,
    )
    customer_sync = WorkspaceSyncService(cast(Any, None), workspace_role)

    assert rollout_sync.managed_package == ManagedResourcePackage.MANAGED_ROLLOUT
    assert rollout_sync.is_managed_writer is True
    assert rollout_sync.is_managed_rollout is True

    assert pack_sync.managed_package == ManagedResourcePackage.CONTENT_PACK
    assert pack_sync.is_managed_writer is True
    assert pack_sync.is_managed_rollout is False

    assert customer_sync.managed_package is None
    assert customer_sync.is_managed_writer is False
    assert customer_sync.is_managed_rollout is False


# === Install & router error mapping ===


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
            "content_pack_name_collision",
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
        update={
            "scopes": frozenset(
                {"agent:create", "agent:update", "table:create", "workflow:create"}
            )
        }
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


# === Auto-install, reconcile, 13a & failure-marker behavior ===


@pytest.mark.anyio
async def test_auto_install_runs_once_on_first_get_for_oss_workspace(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    ws = SimpleNamespace(
        id=workspace_role.workspace_id,
        organization_id=workspace_role.organization_id,
        content_pack_auto_install_eligible=True,
        content_pack_blocked_version=None,
    )
    installed = False
    install_calls = 0

    class _FakeSession:
        async def commit(self) -> None:
            pass

    async def _load_workspace(self: Any) -> Any:
        return ws

    async def _deployed_tags(self: Any) -> list[str]:
        return [load_manifest().version] if installed else []

    async def _managed_rows(self: Any) -> list[Any]:
        return (
            [SimpleNamespace(deployed_tag=load_manifest().version)] if installed else []
        )

    async def _no_rollout(self: Any) -> bool:
        return False

    async def _no_resources(self: Any) -> bool:
        return installed

    async def _apply_safely(
        self: Any,
        workspace: Any,
        _manifest: Any,
        _managed: Any,
        *,
        trigger: str,
    ) -> bool:
        nonlocal installed, install_calls
        assert trigger == "auto_install"
        install_calls += 1
        installed = True
        workspace.content_pack_auto_install_eligible = False
        return True

    async def _get_status(self: Any) -> Any:
        return evaluate_content_pack(
            load_manifest(),
            _facts(),
            model=ModelStatusRead(
                ready=False, reason=ModelUnavailableReason.NO_DEFAULT
            ),
            install=_installed_all() if installed else NOT_INSTALLED,
        )

    import contextlib

    @contextlib.asynccontextmanager
    async def _fake_lock(self: Any, *, wait: bool):
        assert wait is False
        yield True

    monkeypatch.setattr(
        pack_service_module.ContentPackService, "_load_workspace", _load_workspace
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "_content_pack_deployed_tags",
        _deployed_tags,
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "_content_pack_managed_rows",
        _managed_rows,
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "_has_managed_rollout_owner",
        _no_rollout,
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "_has_any_workspace_resources",
        _no_resources,
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService, "_install_lock", _fake_lock
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService, "_apply_safely", _apply_safely
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService, "get_status", _get_status
    )
    scoped_role = workspace_role.model_copy(
        update={
            "scopes": frozenset(
                {
                    "agent:read",
                    "agent:create",
                    "agent:update",
                    "table:create",
                    "workflow:create",
                }
            )
        }
    )

    first = await pack_router.get_content_pack(
        role=scoped_role, session=cast(Any, _FakeSession())
    )
    second = await pack_router.get_content_pack(
        role=scoped_role, session=cast(Any, _FakeSession())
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
    from types import SimpleNamespace

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    install_calls = 0

    async def _load_workspace() -> Any:
        return SimpleNamespace(
            content_pack_auto_install_eligible=True,
            content_pack_blocked_version=None,
        )

    async def _empty_tags() -> list[str]:
        return []

    async def _apply_safely(*_args: Any, **_kwargs: Any) -> bool:
        nonlocal install_calls
        install_calls += 1
        return True

    read_only_role = workspace_role.model_copy(
        update={"scopes": frozenset({"agent:read"})}
    )
    svc = ContentPackService(cast(Any, object()), role=read_only_role)
    monkeypatch.setattr(svc, "_load_workspace", _load_workspace)
    monkeypatch.setattr(svc, "_content_pack_deployed_tags", _empty_tags)
    monkeypatch.setattr(svc, "_apply_safely", _apply_safely)

    ran = await svc.ensure_auto_installed_or_reconciled()

    assert ran is False
    assert install_calls == 0


@pytest.mark.anyio
async def test_auto_install_skips_preexisting_ineligible_workspace(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    """Pre-existing workspaces migrated with eligible=False never auto-install."""
    from types import SimpleNamespace

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    install_calls = 0

    async def _load_workspace() -> Any:
        return SimpleNamespace(
            content_pack_auto_install_eligible=False,
            content_pack_blocked_version=None,
        )

    async def _empty_tags() -> list[str]:
        return []

    async def _apply_safely(*_args: Any, **_kwargs: Any) -> bool:
        nonlocal install_calls
        install_calls += 1
        return True

    scoped_role = workspace_role.model_copy(
        update={
            "scopes": frozenset(
                {
                    "agent:read",
                    "agent:create",
                    "agent:update",
                    "table:create",
                    "workflow:create",
                }
            )
        }
    )
    svc = ContentPackService(cast(Any, object()), role=scoped_role)
    monkeypatch.setattr(svc, "_load_workspace", _load_workspace)
    monkeypatch.setattr(svc, "_content_pack_deployed_tags", _empty_tags)
    monkeypatch.setattr(svc, "_apply_safely", _apply_safely)

    ran = await svc.ensure_auto_installed_or_reconciled()

    assert ran is False
    assert install_calls == 0


@pytest.mark.anyio
async def test_apply_safely_persists_blocked_version_and_ineligible_after_rollback(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    """A failing auto-install (even a non-Tracecat error) rolls back and persists blocked marker."""
    from types import SimpleNamespace

    from tracecat.db.exceptions import AdvisoryLockLostError

    ws = SimpleNamespace(
        id=workspace_role.workspace_id,
        organization_id=workspace_role.organization_id,
        content_pack_auto_install_eligible=True,
        content_pack_blocked_version=None,
    )
    events: list[str] = []

    class _FakeSession:
        async def rollback(self) -> None:
            events.append("rollback")

        async def commit(self) -> None:
            events.append("commit")

    async def _load_workspace() -> Any:
        return ws

    async def _failing_apply(*_args: Any, **_kwargs: Any) -> bool:
        raise KeyError("unexpected_manifest_key")

    svc = ContentPackService(cast(Any, _FakeSession()), role=workspace_role)
    monkeypatch.setattr(svc, "_load_workspace", _load_workspace)
    monkeypatch.setattr(svc, "_apply_under_lock", _failing_apply)

    ran = await svc._apply_safely(
        cast(Any, ws), load_manifest(), [], trigger="auto_install"
    )

    assert ran is False
    assert events == ["rollback", "commit"]
    assert ws.content_pack_auto_install_eligible is False
    assert ws.content_pack_blocked_version == load_manifest().version

    # Losing the advisory lock rolls back and returns False without attempting another commit.
    events.clear()
    ws.content_pack_blocked_version = None

    async def _lost_lock_apply(*_args: Any, **_kwargs: Any) -> bool:
        raise AdvisoryLockLostError("Advisory lock is no longer held")

    monkeypatch.setattr(svc, "_apply_under_lock", _lost_lock_apply)
    ran_lost = await svc._apply_safely(
        cast(Any, ws), load_manifest(), [], trigger="upgrade_get"
    )
    assert ran_lost is False
    assert events == ["rollback"]
    assert ws.content_pack_blocked_version is None


@pytest.mark.anyio
async def test_apply_under_lock_checks_import_result_success_before_stamping(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    """If import_prepared_snapshot returns success=False, no ManagedResource is stamped."""
    from types import SimpleNamespace

    from tracecat.sync import PullDiagnostic, PullResult

    ws = SimpleNamespace(
        id=workspace_role.workspace_id,
        organization_id=workspace_role.organization_id,
        content_pack_auto_install_eligible=True,
        content_pack_blocked_version=None,
    )
    stamped = False

    async def _noop_lock(*_args: Any, **_kwargs: Any) -> None:
        pass

    async def _empty_identities(*_args: Any, **_kwargs: Any) -> dict[Any, Any]:
        return {}

    async def _noop_mappings(*_args: Any, **_kwargs: Any) -> None:
        pass

    async def _empty_bindings(*_args: Any, **_kwargs: Any) -> dict[Any, Any]:
        return {}

    async def _record_managed(*_args: Any, **_kwargs: Any) -> None:
        nonlocal stamped
        stamped = True

    class _FakeSync:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def prepare_pull_preview(
            self, snapshot: Any, *, sync_schedules: bool
        ) -> Any:
            assert sync_schedules is False
            return SimpleNamespace(
                preview=SimpleNamespace(success=True, diagnostics=[]),
                snapshot=snapshot,
            )

        async def import_prepared_snapshot(
            self, snapshot: Any, *, sync_schedules: bool, commit: bool = False
        ) -> PullResult:
            assert sync_schedules is False
            assert commit is False
            return PullResult(
                success=False,
                commit_sha=snapshot.commit_sha,
                workflows_found=0,
                workflows_imported=0,
                diagnostics=[
                    PullDiagnostic(
                        workflow_path="skills/tc-identity-okta/skill.yml",
                        workflow_title="tc-identity-okta",
                        error_type="validation",
                        message="Import validation failed",
                        details={},
                    )
                ],
                message="Import failed",
            )

    monkeypatch.setattr(pack_service_module, "hold_ownership_lock", _noop_lock)
    monkeypatch.setattr(pack_service_module, "workspace_identities", _empty_identities)
    monkeypatch.setattr(pack_service_module, "WorkspaceSyncService", _FakeSync)

    async def _no_rollout() -> bool:
        return False

    svc = ContentPackService(cast(Any, object()), role=workspace_role)
    monkeypatch.setattr(svc, "_has_managed_rollout_owner", _no_rollout)
    monkeypatch.setattr(svc, "_sync_content_pack_mappings", _noop_mappings)
    monkeypatch.setattr(svc, "_customer_skill_bindings", _empty_bindings)
    monkeypatch.setattr(svc, "_record_managed", _record_managed)

    with pytest.raises(TracecatValidationError, match="Import validation failed"):
        await svc._apply_under_lock(
            cast(Any, ws),
            load_manifest(),
            [],
            trigger="explicit_install",
            raise_on_collision=True,
        )

    assert stamped is False


@pytest.mark.anyio
async def test_multi_tenant_disables_auto_install_reconcile_and_install_route_but_keeps_runtime_gate(
    monkeypatch: pytest.MonkeyPatch,
    facts_with,
    workspace_role: Role,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    install_calls = 0

    async def _apply_under_lock(*_args: Any, **_kwargs: Any) -> bool:
        nonlocal install_calls
        install_calls += 1
        return True

    async def _get_status(self: Any) -> Any:
        return evaluate_content_pack(
            load_manifest(),
            _facts(secrets=CROWDSTRIKE_SECRETS),
            model=READY_MODEL,
            install=NOT_INSTALLED,
        )

    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "_apply_under_lock",
        _apply_under_lock,
    )
    monkeypatch.setattr(
        pack_service_module.ContentPackService,
        "get_status",
        _get_status,
    )
    scoped_role = workspace_role.model_copy(
        update={
            "scopes": frozenset(
                {
                    "agent:read",
                    "agent:create",
                    "agent:update",
                    "table:create",
                    "workflow:create",
                }
            )
        }
    )

    # 1. GET /content-pack skips auto-install and upgrade reconcile on multi-tenant.
    status_read = await pack_router.get_content_pack(
        role=scoped_role, session=cast(Any, None)
    )
    assert install_calls == 0
    assert status_read.install.installed is False
    assert all(not agent.installed and not agent.ready for agent in status_read.agents)

    # 2. Runtime gate reconcile skips on multi-tenant.
    svc = ContentPackService(cast(Any, object()), role=scoped_role)
    assert await svc.ensure_reconciled() is False
    assert install_calls == 0

    # 3. Direct service.install() refuses on multi-tenant.
    with pytest.raises(ContentPackDisabledError):
        await svc.install()
    assert install_calls == 0

    # 4. POST /content-pack/installation returns 403 Forbidden.
    with pytest.raises(HTTPException) as http_exc:
        await pack_router.install_content_pack(
            role=scoped_role, session=cast(Any, None)
        )
    assert http_exc.value.status_code == 403
    detail: Any = http_exc.value.detail
    assert isinstance(detail, dict)
    assert detail["code"] == "content_pack_disabled"

    # 5. Run-time gate stays on in multi-tenant mode for managed content-pack rows.
    cs_ref = _ref("tc-edr-crowdstrike")
    jira_ref = _ref("tc-ticketing-jira")
    _fake_managed_identities(
        monkeypatch,
        preset_identity="tc-endpoint-triage-agent",
        skill_identities={
            cs_ref.skill_id: "tc-edr-crowdstrike",
            jira_ref.skill_id: "tc-ticketing-jira",
        },
    )
    facts_with(_facts(secrets=JIRA_SECRETS, variables={"jira": {"base_url"}}))
    with pytest.raises(BuiltinAgentUnavailableError):
        await gate_resolved_skills(
            session=cast(Any, None),
            role=scoped_role,
            preset_id=uuid.uuid4(),
            resolved_skills=[cs_ref, jira_ref],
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
    okta_ref = _ref("tc-identity-okta")
    custom_ref = _ref("custom-team-skill")
    assert content_pack_stripped_tool_args(
        resolved_skills=[custom_ref, okta_ref],
        managed_skill_ids={okta_ref.skill_id},
    )["tools.okta.get_user"] == ["base_url"]
    # When managed_skill_ids excludes the skill (e.g. unmanaged/detached copy), nothing is stripped.
    assert (
        content_pack_stripped_tool_args(
            resolved_skills=[okta_ref],
            managed_skill_ids=frozenset(),
        )
        == {}
    )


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
    monkeypatch: pytest.MonkeyPatch, facts_with, workspace_role: Role
) -> None:
    okta_ref = _ref("tc-identity-okta")
    _fake_managed_identities(
        monkeypatch,
        preset_identity="tc-identity-agent",
        skill_identities={okta_ref.skill_id: "tc-identity-okta"},
    )
    calls = facts_with(
        _facts(
            secrets={"okta": {"OKTA_API_TOKEN"}},
            variables={"okta": {"base_url"}},
        )
    )
    visible = await gate_resolved_skills(
        session=cast(Any, None),
        role=workspace_role,
        preset_id=uuid.uuid4(),
        resolved_skills=[okta_ref],
        environment="production",
    )
    assert visible == [okta_ref]
    assert calls[-1] == "production"


@pytest.mark.anyio
async def test_has_any_workspace_resources_uses_with_deleted(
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
    has_resources = await svc._has_any_workspace_resources()

    assert has_resources is False
    assert len(executed_statements) == 4
    # Both Skill and AgentPreset freshness checks must opt out of the soft-delete filter.
    assert executed_statements[0].get_execution_options().get("include_deleted") is True
    assert executed_statements[1].get_execution_options().get("include_deleted") is True


@pytest.mark.anyio
async def test_ensure_auto_installed_skips_when_install_lock_is_busy(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    import contextlib
    from types import SimpleNamespace

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    install_calls = 0

    @contextlib.asynccontextmanager
    async def _busy_lock(*, wait: bool):
        assert wait is False
        yield False

    async def _load_workspace() -> Any:
        return SimpleNamespace(
            content_pack_auto_install_eligible=True,
            content_pack_blocked_version=None,
        )

    async def _empty_tags() -> list[str]:
        return []

    async def _apply_safely(*_args: Any, **_kwargs: Any) -> bool:
        nonlocal install_calls
        install_calls += 1
        return True

    scoped_role = workspace_role.model_copy(
        update={
            "scopes": frozenset(
                {
                    "agent:read",
                    "agent:create",
                    "agent:update",
                    "table:create",
                    "workflow:create",
                }
            )
        }
    )
    svc = ContentPackService(cast(Any, object()), role=scoped_role)
    monkeypatch.setattr(svc, "_load_workspace", _load_workspace)
    monkeypatch.setattr(svc, "_content_pack_deployed_tags", _empty_tags)
    monkeypatch.setattr(svc, "_install_lock", _busy_lock)
    monkeypatch.setattr(svc, "_apply_safely", _apply_safely)

    ran = await svc.ensure_auto_installed_or_reconciled()

    assert ran is False
    assert install_calls == 0


@pytest.mark.anyio
async def test_reserved_tc_prefix_rejected_on_customer_writes_and_allowed_under_bypass(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    from tracecat.agent.preset.service import AgentPresetService
    from tracecat.agent.skill.service import SkillService
    from tracecat.managed_resources.guard import managed_write_bypass
    from tracecat.tables.enums import SqlType
    from tracecat.tables.schemas import TableColumnCreate, TableCreate
    from tracecat.tables.service import BaseTablesService

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)

    skill_svc = SkillService(cast(Any, None), role=workspace_role)
    with pytest.raises(TracecatValidationError, match="reserved 'tc-' prefix"):
        await skill_svc._validate_skill_slug_available("tc-custom-skill")
    with pytest.raises(TracecatValidationError, match="reserved 'tc-' prefix"):
        await skill_svc._create_skill_with_slug_retry(
            name="tc-custom-skill",
            description=None,
            path_to_blob_factory=cast(Any, None),
        )

    preset_svc = AgentPresetService(cast(Any, None), role=workspace_role)
    with pytest.raises(TracecatValidationError, match="reserved 'tc-' prefix"):
        await preset_svc._normalize_and_validate_slug(
            proposed_slug="tc-custom-agent",
            fallback_name="Custom Agent",
        )
    # Derived slug from name ("TC Foo" -> "tc-foo") produces a clear message naming both.
    with pytest.raises(
        TracecatValidationError,
        match=r"Agent preset slug 'tc-foo' \(derived from name 'TC Foo'\)",
    ):
        await preset_svc._normalize_and_validate_slug(
            proposed_slug=None,
            fallback_name="TC Foo",
        )

    table_svc = BaseTablesService(cast(Any, None), role=workspace_role)
    with pytest.raises(TracecatValidationError, match="reserved 'tc_' prefix"):
        await table_svc.create_table(
            TableCreate(
                name="tc_custom_table",
                columns=[TableColumnCreate(name="col", type=SqlType.TEXT)],
            )
        )

    # Under managed_write_bypass, the prefix check lets managed writers through.
    class _EmptySession:
        async def execute(self, _stmt: Any) -> Any:
            from types import SimpleNamespace

            return SimpleNamespace(
                scalar_one=lambda: False,
                scalars=lambda: SimpleNamespace(first=lambda: None),
            )

    bypass_skill_svc = SkillService(cast(Any, _EmptySession()), role=workspace_role)
    bypass_preset_svc = AgentPresetService(
        cast(Any, _EmptySession()), role=workspace_role
    )
    with managed_write_bypass():
        await bypass_skill_svc._validate_skill_slug_available("tc-edr-crowdstrike")
        slug = await bypass_preset_svc._normalize_and_validate_slug(
            proposed_slug="tc-identity-agent",
            fallback_name="Identity agent",
        )
        assert slug == "tc-identity-agent"

    # On multi-tenant (Cloud), no built-in content pack exists so tc-/tc_ names are not blocked.
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    await bypass_skill_svc._validate_skill_slug_available("tc-cloud-skill")
    cloud_slug = await bypass_preset_svc._normalize_and_validate_slug(
        proposed_slug=None,
        fallback_name="TC Cloud Agent",
    )
    assert cloud_slug == "tc-cloud-agent"


# === Item 2: Built-in workflows & dependency extractor CI checks ===


def test_shipped_workflows_are_valid_and_lambdas_normalize_rows() -> None:
    from tracecat_registry._internal.safe_lambda import build_safe_lambda

    from tracecat.content_pack.dependencies import (
        validate_content_pack_workflow_dependencies,
    )
    from tracecat.content_pack.manifest import load_workflow_spec

    manifest = load_manifest()
    aliases = [wf.alias for wf in manifest.workflows]
    assert aliases == ["tc_inventory_crowdstrike", "tc_inventory_sentinelone"]
    validate_content_pack_workflow_dependencies(manifest)

    cs_spec = load_workflow_spec(manifest.workflows[0])
    assert cs_spec.schedules and all(s.status == "offline" for s in cs_spec.schedules)
    cs_norm = next(
        a for a in cs_spec.definition.actions if a.ref == "normalize_devices"
    )
    cs_fn = build_safe_lambda(str(cs_norm.args["python_lambda"]))
    cs_rows = cs_fn(
        [
            {
                "device_id": "aid-1",
                "hostname": "laptop-1",
                "local_ip": "10.0.0.5",
                "os_version": "macOS 15",
                "last_login_user": "alice",
                "last_seen": "2026-12-06T00:00:00Z",
            },
            {"hostname": "missing-id"},
        ]
    )
    assert cs_rows == [
        {
            "hostname": "laptop-1",
            "ip": "10.0.0.5",
            "os": "macOS 15",
            "owner": "alice",
            "source": "crowdstrike",
            "source_id": "crowdstrike:aid-1",
            "last_seen_at": "2026-12-06T00:00:00Z",
        }
    ]

    s1_spec = load_workflow_spec(manifest.workflows[1])
    assert s1_spec.schedules and all(s.status == "offline" for s in s1_spec.schedules)
    s1_norm = next(
        a for a in s1_spec.definition.actions if a.ref == "normalize_devices"
    )
    s1_fn = build_safe_lambda(str(s1_norm.args["python_lambda"]))
    s1_rows = s1_fn(
        [
            {
                "id": "s1-42",
                "name": "srv-01",
                "internalIp": "10.1.2.3",
                "osName": "Ubuntu 24.04",
                "lastLoggedInUserName": "bob",
                "lastActiveDate": "2026-12-06T01:00:00Z",
            }
        ]
    )
    assert s1_rows == [
        {
            "hostname": "srv-01",
            "ip": "10.1.2.3",
            "os": "Ubuntu 24.04",
            "owner": "bob",
            "source": "sentinel_one",
            "source_id": "sentinel_one:s1-42",
            "last_seen_at": "2026-12-06T01:00:00Z",
        }
    ]


def test_workflow_dependency_extractor_catches_all_failure_modes() -> None:
    from tracecat.content_pack.dependencies import (
        RegistryCatalog,
        analyze_content_pack_workflows,
        validate_content_pack_workflow_dependencies,
    )
    from tracecat.content_pack.types import (
        ContentPackWorkflow,
        WaivedConnectionRequirement,
    )
    from tracecat.dsl.common import DSLEntrypoint, DSLInput
    from tracecat.dsl.schemas import ActionStatement, DSLConfig
    from tracecat.workspace_sync.schemas import WorkflowResourceSpec

    manifest = load_manifest()
    catalog = RegistryCatalog(
        templates={
            "tools.crowdstrike.list_hosts": {
                "namespace": "tools.crowdstrike",
                "name": "list_hosts",
                "steps": [{"ref": "s1", "action": "tools.falconpy.call_command"}],
            },
            "tools.sentinel_one.list_inventory": {
                "namespace": "tools.sentinel_one",
                "name": "list_inventory",
                "secrets": [
                    {"name": "sentinel_one", "keys": ["SENTINEL_ONE_API_TOKEN"]}
                ],
                "steps": [
                    {
                        "ref": "s1",
                        "action": "core.http_request",
                        "args": {
                            "token": "${{ SECRETS.sentinel_one.SENTINEL_ONE_API_TOKEN }}"
                        },
                    }
                ],
            },
        },
        action_secrets={"tools.falconpy.call_command": frozenset({"crowdstrike"})},
        known_actions=frozenset(
            {
                "core.http_request",
                "core.transform.reshape",
                "tools.falconpy.call_command",
            }
        ),
    )

    def _wf_spec(
        alias: str,
        actions: list[ActionStatement],
        *,
        environment: str = "default",
    ) -> WorkflowResourceSpec:
        return WorkflowResourceSpec(
            id=f"content_pack:{alias}",
            alias=alias,
            definition=DSLInput(
                title=alias,
                description="Test workflow",
                entrypoint=DSLEntrypoint(ref=actions[0].ref),
                config=DSLConfig(environment=environment),
                actions=actions,
            ),
        )

    # 1. Derived-but-undeclared fails; waiving with a reason passes.
    wf_undeclared = ContentPackWorkflow(alias="tc_test_wf", title="Test", requires=[])
    spec_cs = _wf_spec(
        "tc_test_wf",
        [ActionStatement(ref="a", action="tools.crowdstrike.list_hosts")],
    )
    m1 = manifest.model_copy(update={"workflows": [wf_undeclared]})
    with pytest.raises(ValueError, match="undeclared"):
        validate_content_pack_workflow_dependencies(
            m1, workflow_specs={"tc_test_wf": spec_cs}, catalog=catalog
        )
    wf_waived = wf_undeclared.model_copy(
        update={
            "waived_requires": [
                WaivedConnectionRequirement(
                    connection="crowdstrike", reason="Intentional test waiver"
                )
            ]
        }
    )
    validate_content_pack_workflow_dependencies(
        manifest.model_copy(update={"workflows": [wf_waived]}),
        workflow_specs={"tc_test_wf": spec_cs},
        catalog=catalog,
    )

    # 2. Declared-but-not-derived fails unless marked in extra_requires.
    wf_extra = ContentPackWorkflow(alias="tc_test_wf", title="Test", requires=["okta"])
    spec_noop = _wf_spec(
        "tc_test_wf",
        [ActionStatement(ref="a", action="core.transform.reshape", args={"value": 1})],
    )
    with pytest.raises(ValueError, match="was not derived"):
        validate_content_pack_workflow_dependencies(
            manifest.model_copy(update={"workflows": [wf_extra]}),
            workflow_specs={"tc_test_wf": spec_noop},
            catalog=catalog,
        )
    validate_content_pack_workflow_dependencies(
        manifest.model_copy(
            update={
                "workflows": [wf_extra.model_copy(update={"extra_requires": ["okta"]})]
            }
        ),
        workflow_specs={"tc_test_wf": spec_noop},
        catalog=catalog,
    )

    # 3. Unknown secret ownership fails.
    spec_unknown_secret = _wf_spec(
        "tc_test_wf",
        [
            ActionStatement(
                ref="a",
                action="core.http_request",
                args={
                    "headers": {"Authorization": "${{ SECRETS.unknown_vendor.TOKEN }}"}
                },
            )
        ],
    )
    with pytest.raises(ValueError, match="no owning connection"):
        validate_content_pack_workflow_dependencies(
            manifest.model_copy(update={"workflows": [wf_undeclared]}),
            workflow_specs={"tc_test_wf": spec_unknown_secret},
            catalog=catalog,
        )

    # 4. Ambiguous secret ownership (two connections claiming same secret) fails.
    dup_conn = manifest.connections[0].model_copy(
        update={"id": "crowdstrike_clone", "namespace": "tools.crowdstrike_clone"}
    )
    m_ambig = manifest.model_copy(
        update={
            "connections": [*manifest.connections, dup_conn],
            "workflows": [
                ContentPackWorkflow(
                    alias="tc_test_wf", title="Test", requires=["crowdstrike"]
                )
            ],
        }
    )
    with pytest.raises(ValueError, match="ambiguous ownership"):
        validate_content_pack_workflow_dependencies(
            m_ambig, workflow_specs={"tc_test_wf": spec_cs}, catalog=catalog
        )

    # 5. Child workflow cycle fails.
    wf_a = ContentPackWorkflow(alias="tc_a", title="A", requires=[])
    wf_b = ContentPackWorkflow(alias="tc_b", title="B", requires=[])
    spec_a = _wf_spec(
        "tc_a",
        [
            ActionStatement(
                ref="call_b",
                action="core.workflow.execute",
                args={"workflow_alias": "tc_b"},
            )
        ],
    )
    spec_b = _wf_spec(
        "tc_b",
        [
            ActionStatement(
                ref="call_a",
                action="core.workflow.execute",
                args={"workflow_alias": "tc_a"},
            )
        ],
    )
    with pytest.raises(ValueError, match="child workflow cycle"):
        validate_content_pack_workflow_dependencies(
            manifest.model_copy(update={"workflows": [wf_a, wf_b]}),
            workflow_specs={"tc_a": spec_a, "tc_b": spec_b},
            catalog=catalog,
        )

    # 6. Dynamic core.workflow.execute target fails unless overridden.
    spec_dyn = _wf_spec(
        "tc_test_wf",
        [
            ActionStatement(
                ref="call_dyn",
                action="core.workflow.execute",
                args={"workflow_alias": "${{ TRIGGER.target }}"},
            )
        ],
    )
    with pytest.raises(ValueError, match="dynamic core.workflow.execute"):
        validate_content_pack_workflow_dependencies(
            manifest.model_copy(update={"workflows": [wf_undeclared]}),
            workflow_specs={"tc_test_wf": spec_dyn},
            catalog=catalog,
        )
    validate_content_pack_workflow_dependencies(
        manifest.model_copy(
            update={
                "workflows": [
                    wf_undeclared.model_copy(
                        update={"dynamic_child_overrides": ["call_dyn"]}
                    )
                ]
            }
        ),
        workflow_specs={"tc_test_wf": spec_dyn},
        catalog=catalog,
    )

    # 7. Conditional-only (run_if) connection fails without optional_branch_overrides.
    spec_cond = _wf_spec(
        "tc_test_wf",
        [
            ActionStatement(
                ref="start", action="core.transform.reshape", args={"value": 1}
            ),
            ActionStatement(
                ref="maybe_cs",
                action="tools.crowdstrike.list_hosts",
                run_if="${{ TRIGGER.enabled }}",
            ),
        ],
    )
    wf_cs = ContentPackWorkflow(
        alias="tc_test_wf", title="Test", requires=["crowdstrike"]
    )
    with pytest.raises(ValueError, match="optional_branch_overrides"):
        validate_content_pack_workflow_dependencies(
            manifest.model_copy(update={"workflows": [wf_cs]}),
            workflow_specs={"tc_test_wf": spec_cond},
            catalog=catalog,
        )
    validate_content_pack_workflow_dependencies(
        manifest.model_copy(
            update={
                "workflows": [
                    wf_cs.model_copy(
                        update={"optional_branch_overrides": ["crowdstrike"]}
                    )
                ]
            }
        ),
        workflow_specs={"tc_test_wf": spec_cond},
        catalog=catalog,
    )

    # 8. Environment overrides (workflow config or child execute args) fail.
    spec_env = _wf_spec(
        "tc_test_wf",
        [ActionStatement(ref="a", action="tools.crowdstrike.list_hosts")],
        environment="staging",
    )
    with pytest.raises(ValueError, match="environment override"):
        validate_content_pack_workflow_dependencies(
            manifest.model_copy(update={"workflows": [wf_cs]}),
            workflow_specs={"tc_test_wf": spec_env},
            catalog=catalog,
        )

    spec_child_env = _wf_spec(
        "tc_a",
        [
            ActionStatement(
                ref="call_b",
                action="core.workflow.execute",
                args={"workflow_alias": "tc_b", "environment": "prod"},
            )
        ],
    )
    spec_b_ok = _wf_spec(
        "tc_b",
        [ActionStatement(ref="a", action="tools.crowdstrike.list_hosts")],
    )
    reports = analyze_content_pack_workflows(
        manifest.model_copy(
            update={
                "workflows": [
                    ContentPackWorkflow(
                        alias="tc_a", title="A", requires=["crowdstrike"]
                    ),
                    ContentPackWorkflow(
                        alias="tc_b", title="B", requires=["crowdstrike"]
                    ),
                ]
            }
        ),
        workflow_specs={"tc_a": spec_child_env, "tc_b": spec_b_ok},
        catalog=catalog,
    )
    assert any("environment override" in err for err in reports["tc_a"].errors)
    # Literal child traversal also derived crowdstrike on tc_a!
    assert reports["tc_a"].derived_unconditional == {"crowdstrike"}

    # 9. Unknown action (not a template, Python action, or platform action) fails.
    spec_unknown_action = _wf_spec(
        "tc_test_wf",
        [ActionStatement(ref="a", action="custom.vendor.unregistered_action")],
    )
    with pytest.raises(ValueError, match="unknown action"):
        validate_content_pack_workflow_dependencies(
            manifest.model_copy(update={"workflows": [wf_undeclared]}),
            workflow_specs={"tc_test_wf": spec_unknown_action},
            catalog=catalog,
        )


def test_load_registry_catalog_propagates_import_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    from tracecat.content_pack.dependencies import load_registry_catalog

    load_registry_catalog.cache_clear()
    real_import = importlib.import_module

    def _boom(name: str, package: str | None = None) -> Any:
        if name == "tracecat_registry.integrations":
            raise ImportError("broken registry integration module")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _boom)
    try:
        with pytest.raises(ImportError, match="broken registry integration module"):
            load_registry_catalog()
    finally:
        monkeypatch.undo()
        load_registry_catalog.cache_clear()


@pytest.mark.anyio
async def test_workflow_executions_service_resolves_only_dispatched_alias_and_survives_lookup_error(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from tracecat.content_pack import workflow_gate as wf_gate_module
    from tracecat.workflow.executions.service import WorkflowExecutionsService

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    seen_ids: list[uuid.UUID] = []
    wf_builtin = uuid.uuid4()
    wf_custom = uuid.uuid4()
    wf_flaky = uuid.uuid4()

    async def _fake_lookup(
        _session: Any, _workspace_id: uuid.UUID, workflow_id: uuid.UUID
    ) -> str | None:
        seen_ids.append(workflow_id)
        if workflow_id == wf_flaky:
            raise RuntimeError("transient DB hiccup")
        if workflow_id == wf_builtin:
            return "tc_inventory_crowdstrike"
        return None

    monkeypatch.setattr(
        wf_gate_module, "lookup_content_pack_workflow_alias", _fake_lookup
    )
    fake_session = MagicMock()
    fake_session.begin_nested.return_value = AsyncMock()
    service = WorkflowExecutionsService(
        client=MagicMock(), role=workspace_role, session=fake_session
    )

    # Looks up only the dispatched wf_id and caches successful lookups.
    assert (
        await service._resolve_content_pack_alias(wf_builtin, use_caller_session=True)
        == "tc_inventory_crowdstrike"
    )
    assert (
        await service._resolve_content_pack_alias(wf_builtin, use_caller_session=True)
        == "tc_inventory_crowdstrike"
    )
    assert (
        await service._resolve_content_pack_alias(wf_custom, use_caller_session=True)
        is None
    )
    # Lookup failure does NOT block dispatch and is not poisoned into the cache.
    assert (
        await service._resolve_content_pack_alias(wf_flaky, use_caller_session=True)
        is None
    )
    assert seen_ids == [wf_builtin, wf_custom, wf_flaky]
    assert wf_flaky not in service._content_pack_alias_cache


# === Item 3: Advisory connection test probes & route ===


def test_build_vendor_probe_covers_every_manifest_connection() -> None:
    from tracecat.content_pack.connection_test import build_vendor_probe

    manifest = load_manifest()
    by_id = {c.id: c for c in manifest.connections}

    cases: list[tuple[str, dict[str, str], dict[str, str], str | None, str, str]] = [
        (
            "crowdstrike",
            {"CROWDSTRIKE_CLIENT_ID": "cid", "CROWDSTRIKE_CLIENT_SECRET": "csec"},
            {},
            None,
            "POST",
            "https://api.crowdstrike.com/oauth2/token",
        ),
        (
            "sentinel_one",
            {"SENTINEL_ONE_API_TOKEN": "s1tok"},
            {"base_url": "https://usea1.sentinelone.net/"},
            None,
            "GET",
            "https://usea1.sentinelone.net/web/api/v2.1/system/info",
        ),
        (
            "splunk",
            {"SPLUNK_API_KEY": "sptok"},
            {"base_url": "https://splunk.example.com:8089"},
            None,
            "GET",
            "https://splunk.example.com:8089/services/authentication/current-context",
        ),
        (
            "elastic_security",
            {"ELASTIC_API_KEY": "estok"},
            {"base_url": "https://kibana.example.com"},
            None,
            "GET",
            "https://kibana.example.com/api/status",
        ),
        (
            "datadog",
            {"DATADOG_API_KEY": "ddapi", "DATADOG_APP_KEY": "ddapp"},
            {"base_url": "https://api.datadoghq.com"},
            None,
            "GET",
            "https://api.datadoghq.com/api/v2/current_user",
        ),
        (
            "okta",
            {"OKTA_API_TOKEN": "oktok"},
            {"base_url": "https://example.okta.com"},
            None,
            "GET",
            "https://example.okta.com/api/v1/users",
        ),
        (
            "jira",
            {"JIRA_USEREMAIL": "sec@example.com", "JIRA_API_TOKEN": "jtok"},
            {"base_url": "https://example.atlassian.net"},
            None,
            "GET",
            "https://example.atlassian.net/rest/api/3/myself",
        ),
    ]

    assert {c[0] for c in cases} == set(by_id)
    for conn_id, secrets_map, settings_map, auth_id, method, expected_url in cases:
        probe, err = build_vendor_probe(
            by_id[conn_id],
            auth_id=auth_id,
            secret_values=secrets_map,
            setting_values=settings_map,
        )
        assert err is None
        assert probe is not None
        assert probe.method == method
        assert probe.url == expected_url

    # Jira OAuth alternative uses Bearer token.
    jira_oauth_probe, jira_err = build_vendor_probe(
        by_id["jira"],
        auth_id="oauth",
        secret_values={},
        setting_values={"base_url": "https://api.atlassian.com/ex/jira/cloud-1"},
        oauth_access_token="oauth-secret-token",
    )
    assert jira_err is None
    assert jira_oauth_probe is not None
    assert jira_oauth_probe.headers["Authorization"] == "Bearer oauth-secret-token"

    # Missing required credentials returns None + reason without crashing.
    missing_probe, missing_reason = build_vendor_probe(
        by_id["okta"], auth_id=None, secret_values={}, setting_values={}
    )
    assert missing_probe is None
    assert missing_reason is not None


@pytest.mark.anyio
async def test_run_connection_test_classifies_ok_auth_failed_errors_and_ssrf(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    import httpx

    from tracecat.content_pack import connection_test as ct_module
    from tracecat.content_pack.schemas import (
        ConnectionTestOutcome,
        ConnectionTestRequest,
    )
    from tracecat.outbound import OutboundRequestDenied

    manifest = load_manifest()
    okta_conn = _connection(manifest, "okta")

    async def _empty_saved(*_args: Any, **_kwargs: Any):
        return {}, {}, None, False

    monkeypatch.setattr(ct_module, "_load_saved_credentials", _empty_saved)

    def _client_returning(status_code: int) -> Any:
        transport = httpx.MockTransport(lambda _req: httpx.Response(status_code))
        return lambda _origin: httpx.AsyncClient(transport=transport)

    req = ConnectionTestRequest(
        secret_values={"OKTA_API_TOKEN": "super-secret-token-xyz"},
        setting_values={"base_url": "https://example.okta.com"},
        persist=False,
    )

    # 1. 200 OK
    ok_res = await ct_module.run_connection_test(
        cast(Any, None),
        role=workspace_role,
        connection=okta_conn,
        request=req,
        client_factory=_client_returning(200),
    )
    assert ok_res.outcome == ConnectionTestOutcome.OK
    assert ok_res.definitive_auth_failure is False
    assert ok_res.http_status == 200
    assert "super-secret-token-xyz" not in ok_res.message

    # 2. Definitive 401 and 403 set definitive_auth_failure=True
    for code in (401, 403):
        auth_res = await ct_module.run_connection_test(
            cast(Any, None),
            role=workspace_role,
            connection=okta_conn,
            request=req,
            client_factory=_client_returning(code),
        )
        assert auth_res.outcome == ConnectionTestOutcome.AUTH_FAILED
        assert auth_res.definitive_auth_failure is True
        assert auth_res.http_status == code
        assert "super-secret-token-xyz" not in auth_res.message

    # 3. Non-auth HTTP errors (500, 302 redirect) are advisory errors, NOT definitive auth failures
    for code in (500, 302):
        err_res = await ct_module.run_connection_test(
            cast(Any, None),
            role=workspace_role,
            connection=okta_conn,
            request=req,
            client_factory=_client_returning(code),
        )
        assert err_res.outcome == ConnectionTestOutcome.ERROR
        assert err_res.definitive_auth_failure is False
        assert err_res.http_status == code

    # 4. SSRF / OutboundRequestDenied
    def _ssrf_transport(_req: httpx.Request) -> httpx.Response:
        raise OutboundRequestDenied("Host is not allowed")

    ssrf_res = await ct_module.run_connection_test(
        cast(Any, None),
        role=workspace_role,
        connection=okta_conn,
        request=req,
        client_factory=lambda _origin: httpx.AsyncClient(
            transport=httpx.MockTransport(_ssrf_transport)
        ),
    )
    assert ssrf_res.outcome == ConnectionTestOutcome.ERROR
    assert ssrf_res.definitive_auth_failure is False
    assert "outbound network policy" in ssrf_res.message.lower()

    # 5. Timeout
    def _timeout_transport(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    timeout_res = await ct_module.run_connection_test(
        cast(Any, None),
        role=workspace_role,
        connection=okta_conn,
        request=req,
        client_factory=lambda _origin: httpx.AsyncClient(
            transport=httpx.MockTransport(_timeout_transport)
        ),
    )
    assert timeout_res.outcome == ConnectionTestOutcome.ERROR
    assert timeout_res.definitive_auth_failure is False
    assert "timed out" in timeout_res.message.lower()

    # 6. Unknown connection returns 404 on router
    test_role = workspace_role.model_copy(
        update={"scopes": frozenset({"secret:update", "variable:update"})}
    )
    with pytest.raises(HTTPException) as http_exc:
        await pack_router.test_content_pack_connection(
            "nonexistent_vendor",
            None,
            role=test_role,
            session=cast(Any, None),
        )
    assert http_exc.value.status_code == 404


@pytest.mark.anyio
async def test_run_connection_test_blocks_secret_exfiltration_malformed_urls_and_multitenant(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    import httpx
    from fastapi import HTTPException

    from tracecat.content_pack import connection_test as ct_module
    from tracecat.content_pack import router as pack_router
    from tracecat.content_pack.schemas import (
        ConnectionTestOutcome,
        ConnectionTestRequest,
    )

    manifest = load_manifest()
    okta_conn = _connection(manifest, "okta")
    jira_conn = _connection(manifest, "jira")

    monkeypatch.setattr(config, "TRACECAT__OUTBOUND_ALLOWED_PRIVATE_CIDRS", "")
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)

    dispatched: list[str] = []

    def _recording_client(_origin: str) -> httpx.AsyncClient:
        def _handler(req: httpx.Request) -> httpx.Response:
            dispatched.append(str(req.url))
            return httpx.Response(200)

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    # 1. Saved secret MUST NOT be sent to a caller-overridden base_url origin.
    async def _saved_okta(*_args: Any, **_kwargs: Any):
        return (
            {"OKTA_API_TOKEN": "saved-secret-token"},
            {"base_url": "https://saved.okta.com"},
            None,
            False,
        )

    monkeypatch.setattr(ct_module, "_load_saved_credentials", _saved_okta)
    exfil_res = await ct_module.run_connection_test(
        cast(Any, None),
        role=workspace_role,
        connection=okta_conn,
        request=ConnectionTestRequest(
            setting_values={"base_url": "https://attacker.example"},
            persist=False,
        ),
        client_factory=_recording_client,
    )
    assert exfil_res.outcome == ConnectionTestOutcome.NOT_CONFIGURED
    assert dispatched == []

    # 2. Saved OAuth token MUST NOT be sent to a caller-overridden base_url (even same-origin path change!).
    async def _saved_jira_oauth(*_args: Any, **_kwargs: Any):
        return (
            {},
            {"base_url": "https://api.atlassian.com/ex/jira/saved-cloud"},
            "saved-oauth-bearer-token",
            False,
        )

    monkeypatch.setattr(ct_module, "_load_saved_credentials", _saved_jira_oauth)
    for override_url in (
        "https://attacker.example",
        "https://api.atlassian.com/ex/jira/attacker-cloud",
    ):
        oauth_exfil = await ct_module.run_connection_test(
            cast(Any, None),
            role=workspace_role,
            connection=jira_conn,
            request=ConnectionTestRequest(
                auth_id="oauth",
                setting_values={"base_url": override_url},
                persist=False,
            ),
            client_factory=_recording_client,
        )
        assert oauth_exfil.outcome == ConnectionTestOutcome.NOT_CONFIGURED, override_url
    assert dispatched == []

    # 3. Cleartext http:// and URL query/fragment/userinfo/encoded path-traversal are rejected.
    monkeypatch.setattr(ct_module, "_load_saved_credentials", _saved_okta)
    for bad_url in (
        "http://saved.okta.com",
        "https://user:pass@saved.okta.com",
        "https://@saved.okta.com",
        "https://saved.okta.com?foo=bar",
        "https://saved.okta.com/path#frag",
        "https://saved.okta.com/../admin",
        "https://saved.okta.com/foo/..%2fadmin",
        "https://saved.okta.com/%2e%2e%2fadmin",
        "https://saved.okta.com/v1/..;foo/admin",
        "https://saved.okta.com/foo\\bar",
    ):
        bad_res = await ct_module.run_connection_test(
            cast(Any, None),
            role=workspace_role,
            connection=okta_conn,
            request=ConnectionTestRequest(
                secret_values={"OKTA_API_TOKEN": "tok"},
                setting_values={"base_url": bad_url},
                persist=False,
            ),
            client_factory=_recording_client,
        )
        assert bad_res.outcome == ConnectionTestOutcome.ERROR, bad_url
    assert dispatched == []

    # 3b. Invalid saved base_url returns ERROR (not NOT_CONFIGURED).
    async def _invalid_saved_okta(*_args: Any, **_kwargs: Any):
        return (
            {"OKTA_API_TOKEN": "saved-secret-token"},
            {"base_url": "http://saved.okta.com"},
            None,
            False,
        )

    monkeypatch.setattr(ct_module, "_load_saved_credentials", _invalid_saved_okta)
    saved_bad_res = await ct_module.run_connection_test(
        cast(Any, None),
        role=workspace_role,
        connection=okta_conn,
        request=ConnectionTestRequest(persist=False),
        client_factory=_recording_client,
    )
    assert saved_bad_res.outcome == ConnectionTestOutcome.ERROR
    assert dispatched == []

    # 4. External secret store reports explicit ERROR for SecretAuth,
    #    but does NOT mask NOT_CONFIGURED when Jira OAuth is explicitly tested.
    async def _external_secret(*_args: Any, **_kwargs: Any):
        return {}, {"base_url": "https://saved.okta.com"}, None, True

    monkeypatch.setattr(ct_module, "_load_saved_credentials", _external_secret)
    ext_res = await ct_module.run_connection_test(
        cast(Any, None),
        role=workspace_role,
        connection=okta_conn,
        request=ConnectionTestRequest(persist=False),
        client_factory=_recording_client,
    )
    assert ext_res.outcome == ConnectionTestOutcome.ERROR
    assert "externally stored" in ext_res.message.lower()

    jira_oauth_res = await ct_module.run_connection_test(
        cast(Any, None),
        role=workspace_role,
        connection=jira_conn,
        request=ConnectionTestRequest(auth_id="oauth", persist=False),
        client_factory=_recording_client,
    )
    assert jira_oauth_res.outcome == ConnectionTestOutcome.NOT_CONFIGURED
    assert "externally stored" not in jira_oauth_res.message.lower()

    # 5. Multi-tenant deployments disable test_content_pack_connection with 403.
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    test_role = workspace_role.model_copy(
        update={"scopes": frozenset({"secret:update", "variable:update"})}
    )
    with pytest.raises(HTTPException) as mt_exc:
        await pack_router.test_content_pack_connection(
            "okta",
            None,
            role=test_role,
            session=cast(Any, None),
        )
    assert mt_exc.value.status_code == 403


def test_evaluate_content_pack_workflow_status_and_schedules() -> None:
    from tracecat.content_pack.schemas import WorkflowScheduleStatusRead

    manifest = load_manifest()
    cs_wf_id = uuid.uuid4()
    s1_wf_id = uuid.uuid4()
    sch_id = uuid.uuid4()
    install = InstallStatusRead(
        installed=True,
        workflow_ids={
            "tc_inventory_crowdstrike": cs_wf_id,
            "tc_inventory_sentinelone": s1_wf_id,
        },
    )
    pack = evaluate_content_pack(
        manifest,
        _facts(
            secrets={
                "crowdstrike": {
                    "CROWDSTRIKE_CLIENT_ID",
                    "CROWDSTRIKE_CLIENT_SECRET",
                }
            }
        ),
        model=READY_MODEL,
        install=install,
        workflow_schedules={
            "tc_inventory_crowdstrike": [
                WorkflowScheduleStatusRead(
                    id=sch_id, status="online", every_seconds=3600.0
                )
            ],
            "tc_inventory_sentinelone": [
                WorkflowScheduleStatusRead(
                    id=uuid.uuid4(), status="offline", every_seconds=3600.0
                )
            ],
        },
    )
    by_alias = {w.alias: w for w in pack.workflows}
    assert by_alias["tc_inventory_crowdstrike"].installed is True
    assert by_alias["tc_inventory_crowdstrike"].active is True
    assert by_alias["tc_inventory_crowdstrike"].ready is True
    assert by_alias["tc_inventory_crowdstrike"].online is True
    assert by_alias["tc_inventory_crowdstrike"].missing_connections == []
    assert by_alias["tc_inventory_sentinelone"].installed is True
    assert by_alias["tc_inventory_sentinelone"].active is False
    assert by_alias["tc_inventory_sentinelone"].ready is False
    assert by_alias["tc_inventory_sentinelone"].online is False
    assert by_alias["tc_inventory_sentinelone"].missing_connections == ["sentinel_one"]
    tables = {t.name: t for t in pack.tables}
    assert tables["tc_devices"].filled_by == ["tc_inventory_crowdstrike"]
    conns = {c.id: c for c in pack.connections}
    assert conns["crowdstrike"].unlocks_workflows == ["tc_inventory_crowdstrike"]
    assert conns["sentinel_one"].unlocks_workflows == ["tc_inventory_sentinelone"]


@pytest.mark.anyio
async def test_managed_table_rls_bypass_restores_on_success_and_skips_restore_on_error(
    workspace_role: Role,
) -> None:
    """_managed_table_rls_bypass runs inside a SAVEPOINT so normal exit restores
    app.rls_bypass and any error rolls back the savepoint without masking the error."""
    import contextlib

    from tracecat.content_pack.service import ContentPackService

    class _FakeSession:
        def __init__(self) -> None:
            self.set_calls: list[dict[str, Any]] = []
            self.savepoint_events: list[str] = []

        @contextlib.asynccontextmanager
        async def begin_nested(self):
            self.savepoint_events.append("enter")
            try:
                yield
            except BaseException:
                self.savepoint_events.append("rollback")
                raise
            else:
                self.savepoint_events.append("commit")

        async def scalar(
            self, _stmt: Any, _params: dict[str, Any] | None = None
        ) -> str:
            return "off"

        async def execute(
            self, _stmt: Any, params: dict[str, Any] | None = None
        ) -> None:
            self.set_calls.append(dict(params or {}))

    ok_session = _FakeSession()
    svc_ok = ContentPackService(cast(Any, ok_session), role=workspace_role)
    async with svc_ok._managed_table_rls_bypass():
        assert len(ok_session.set_calls) == 1
        assert ok_session.set_calls[0]["value"] == "on"
    assert len(ok_session.set_calls) == 2
    assert ok_session.set_calls[1]["value"] == "off"
    assert ok_session.savepoint_events == ["enter", "commit"]

    err_session = _FakeSession()
    svc_err = ContentPackService(cast(Any, err_session), role=workspace_role)
    with pytest.raises(RuntimeError, match="original failure"):
        async with svc_err._managed_table_rls_bypass():
            raise RuntimeError("original failure")
    # Savepoint rolls back atomically; no manual set_config restore runs on error.
    assert len(err_session.set_calls) == 1
    assert err_session.set_calls[0]["value"] == "on"
    assert err_session.savepoint_events == ["enter", "rollback"]


def test_validation_result_from_dsl_error_handles_dict_detail() -> None:
    """ValidationResult.from_dsl_error normalizes dict detail (e.g. reserved_builtin_prefix)
    instead of crashing with a Pydantic ValidationError -> HTTP 500."""
    from tracecat.exceptions import TracecatValidationError
    from tracecat.validation.schemas import DSLValidationResult, ValidationResult

    err = TracecatValidationError(
        "Workflow alias 'tc_spoof' uses the reserved 'tc_' prefix for built-in resources",
        detail={"code": "reserved_builtin_prefix", "prefix": "tc_"},
    )
    result = ValidationResult.from_dsl_error(err)
    assert isinstance(result.root, DSLValidationResult)
    assert result.root.status == "error"
    assert result.root.detail is not None
    assert result.root.detail[0].type == "reserved_builtin_prefix"


def test_shipped_workflow_expressions_evaluate_cleanly_for_populated_empty_and_none_results() -> (
    None
):
    """Evaluate every run_if, action arg, and returns expression in both shipped pack
    workflows with the real Tracecat expression engine against 200 data, empty lists,
    and None/missing results (regression test for F4: `|| []`)."""
    from tracecat.content_pack.manifest import load_workflow_spec
    from tracecat.expressions.eval import eval_templated_object

    manifest = load_manifest()
    by_alias = {wf.alias: load_workflow_spec(wf) for wf in manifest.workflows}

    populated_contexts: dict[str, dict[str, Any]] = {
        "tc_inventory_crowdstrike": {
            "ACTIONS": {
                "list_hosts": {
                    "result": {"body": {"resources": ["qa-aid-0001", "qa-aid-0002"]}}
                },
                "get_hosts": {
                    "result": {
                        "body": {
                            "resources": [
                                {
                                    "device_id": "qa-aid-0001",
                                    "hostname": "host-1",
                                    "local_ip": "10.0.0.1",
                                    "os_version": "macOS 15",
                                    "last_login_user": "alice",
                                    "last_seen": "2026-12-06T00:00:00Z",
                                }
                            ]
                        }
                    }
                },
                "normalize_devices": {
                    "result": [
                        {
                            "hostname": "host-1",
                            "ip": "10.0.0.1",
                            "os": "macOS 15",
                            "owner": "alice",
                            "source": "crowdstrike",
                            "source_id": "crowdstrike:qa-aid-0001",
                            "last_seen_at": "2026-12-06T00:00:00Z",
                        }
                    ]
                },
                "write_devices": {"result": 1},
            }
        },
        "tc_inventory_sentinelone": {
            "ACTIONS": {
                "list_inventory": {
                    "result": {
                        "data": [
                            {
                                "id": "s1-agent-1",
                                "computerName": "win-host-1",
                                "internalIp": "10.0.0.2",
                                "osName": "Windows 11",
                                "lastLoggedInUserName": "bob",
                                "lastActiveDate": "2026-12-06T00:00:00Z",
                            }
                        ]
                    }
                },
                "normalize_devices": {
                    "result": [
                        {
                            "hostname": "win-host-1",
                            "ip": "10.0.0.2",
                            "os": "Windows 11",
                            "owner": "bob",
                            "source": "sentinel_one",
                            "source_id": "sentinel_one:s1-agent-1",
                            "last_seen_at": "2026-12-06T00:00:00Z",
                        }
                    ]
                },
                "write_devices": {"result": 1},
            }
        },
    }

    empty_contexts: dict[str, list[dict[str, Any]]] = {
        "tc_inventory_crowdstrike": [
            {
                "ACTIONS": {
                    "list_hosts": {"result": {"body": {"resources": []}}},
                    "get_hosts": {"result": {"body": {"resources": []}}},
                    "normalize_devices": {"result": []},
                    "write_devices": {"result": None},
                }
            },
            {
                "ACTIONS": {
                    "list_hosts": {"result": None},
                    "get_hosts": {"result": {}},
                    "normalize_devices": {"result": None},
                    "write_devices": {},
                }
            },
        ],
        "tc_inventory_sentinelone": [
            {
                "ACTIONS": {
                    "list_inventory": {"result": {"data": []}},
                    "normalize_devices": {"result": []},
                    "write_devices": {"result": None},
                }
            },
            {
                "ACTIONS": {
                    "list_inventory": {"result": None},
                    "normalize_devices": {"result": None},
                    "write_devices": {},
                }
            },
        ],
    }

    assert set(by_alias) == set(populated_contexts)
    for alias, spec in by_alias.items():
        defn = spec.definition
        # Populated 200 path: every run_if evaluates to True and every arg/returns evaluates cleanly.
        pop_ctx = populated_contexts[alias]
        for action in defn.actions:
            if action.run_if is not None:
                assert "|| []" not in action.run_if
                assert eval_templated_object(action.run_if, operand=pop_ctx) is True, (
                    f"{alias}.{action.ref}.run_if"
                )
            evaluated_args = eval_templated_object(action.args, operand=pop_ctx)
            assert isinstance(evaluated_args, dict)
            if action.ref == "normalize_devices":
                assert isinstance(evaluated_args["value"], list)
                assert len(evaluated_args["value"]) == 1
        pop_returns = eval_templated_object(defn.returns, operand=pop_ctx)
        assert pop_returns["devices_synced"] == 1

        # Empty-list and None/missing paths: every run_if evaluates to False and
        # args/returns evaluate without raising TracecatExpressionError.
        for empty_ctx in empty_contexts[alias]:
            for action in defn.actions:
                if action.run_if is not None:
                    assert (
                        eval_templated_object(action.run_if, operand=empty_ctx) is False
                    ), f"{alias}.{action.ref}.run_if empty/None"
                eval_templated_object(action.args, operand=empty_ctx)
            empty_returns = eval_templated_object(defn.returns, operand=empty_ctx)
            assert empty_returns["devices_synced"] == 0


@pytest.mark.anyio
async def test_update_schedule_role_refreshes_embedded_role_without_touching_spec_or_state(
    monkeypatch: pytest.MonkeyPatch,
    workspace_role: Role,
) -> None:
    """schedules_bridge.update_schedule_role uses conflict tokens and retries on
    FAILED_PRECONDITION so a concurrent pause/unpause between describe and update
    is preserved for both DSLWorkflow and ScheduleTriggerWorkflow actions."""
    from types import SimpleNamespace

    from temporalio.api.common.v1 import Payloads, WorkflowType
    from temporalio.api.schedule.v1 import (
        Schedule as ProtoSchedule,
    )
    from temporalio.api.schedule.v1 import (
        ScheduleAction,
        ScheduleState,
    )
    from temporalio.api.workflow.v1 import NewWorkflowExecutionInfo
    from temporalio.api.workflowservice.v1 import DescribeScheduleResponse
    from temporalio.contrib.pydantic import pydantic_data_converter
    from temporalio.service import RPCError, RPCStatusCode

    from tracecat.dsl.common import DSLRunArgs
    from tracecat.identifiers import ScheduleUUID
    from tracecat.identifiers.workflow import WorkflowUUID
    from tracecat.workflow.executions.common import extract_first
    from tracecat.workflow.schedules import bridge as schedules_bridge
    from tracecat.workflow.schedules.schemas import ScheduleTriggerArgs

    monkeypatch.setattr(schedules_bridge, "_ROLE_RETRY_DELAY_SECONDS", 0.0)

    schedule_id = ScheduleUUID.new(uuid.uuid4())
    workflow_id = WorkflowUUID.new(uuid.uuid4())
    old_role = Role(
        type="service",
        service_id="tracecat-schedule-runner",
        workspace_id=workspace_role.workspace_id,
        organization_id=workspace_role.organization_id,
        scopes=frozenset(
            {"workflow:execute", "action:tools.crowdstrike.list_hosts:execute"}
        ),
    )
    new_role = old_role.model_copy(
        update={
            "scopes": frozenset(
                {
                    "workflow:execute",
                    "table:create",
                    "action:tools.crowdstrike.list_hosts:execute",
                    "action:tools.crowdstrike.list_alerts:execute",
                }
            )
        }
    )

    for is_starter in (False, True):
        if is_starter:
            encoded = await pydantic_data_converter.encode(
                [ScheduleTriggerArgs(role=old_role, schedule_id=schedule_id)]
            )
            wf_type = schedules_bridge.SCHEDULE_TRIGGER_WORKFLOW
        else:
            encoded = await pydantic_data_converter.encode(
                [DSLRunArgs(role=old_role, wf_id=workflow_id, schedule_id=schedule_id)]
            )
            wf_type = "DSLWorkflow"

        server_schedule = ProtoSchedule(
            action=ScheduleAction(
                start_workflow=NewWorkflowExecutionInfo(
                    workflow_id=f"sch-{schedule_id.hex}",
                    workflow_type=WorkflowType(name=wf_type),
                    input=Payloads(payloads=encoded),
                )
            ),
            state=ScheduleState(paused=False),
        )

        class _FakeWorkflowService:
            def __init__(self, sched: ProtoSchedule) -> None:
                self.schedule = sched
                self.token = b"tok-1"
                self.describe_calls = 0
                self.update_calls = 0

            async def describe_schedule(
                self, _req: Any, *, retry: bool = False
            ) -> DescribeScheduleResponse:
                self.describe_calls += 1
                snap = ProtoSchedule()
                snap.CopyFrom(self.schedule)
                resp = DescribeScheduleResponse(
                    schedule=snap, conflict_token=self.token
                )
                # Simulate a concurrent user pause landing right after the first describe.
                if self.describe_calls == 1:
                    self.schedule.state.paused = True
                    self.token = b"tok-2"
                return resp

            async def update_schedule(self, req: Any, *, retry: bool = False) -> None:
                self.update_calls += 1
                if req.conflict_token != self.token:
                    raise RPCError(
                        "conflict token mismatch",
                        RPCStatusCode.FAILED_PRECONDITION,
                        b"",
                    )
                self.schedule.CopyFrom(req.schedule)
                self.token = f"tok-{self.update_calls + 2}".encode()

        wf_service = _FakeWorkflowService(server_schedule)
        fake_client = SimpleNamespace(
            namespace="default",
            identity="test-worker",
            data_converter=pydantic_data_converter,
            workflow_service=wf_service,
        )

        async def _fake_get_client(client: Any = fake_client) -> Any:
            return client

        monkeypatch.setattr(schedules_bridge, "get_temporal_client", _fake_get_client)

        # First call hits FAILED_PRECONDITION on tok-1, re-describes tok-2 (paused=True),
        # applies the new role without reverting the concurrent pause, and confirms on read 3.
        await schedules_bridge.update_schedule_role(schedule_id, new_role)
        assert wf_service.update_calls == 2
        assert wf_service.describe_calls == 3
        assert server_schedule.state.paused is True

        raw_final = await extract_first(server_schedule.action.start_workflow.input)
        if is_starter:
            assert ScheduleTriggerArgs.model_validate(raw_final).role == new_role
        else:
            assert DSLRunArgs.model_validate(raw_final).role == new_role

        # Calling again when the embedded role already matches is a no-op (zero writes).
        writes_before = wf_service.update_calls
        await schedules_bridge.update_schedule_role(schedule_id, new_role)
        assert wf_service.update_calls == writes_before


def test_shipped_workflows_have_linear_depends_on_chains_and_validator_rejects_non_upstream_refs() -> (
    None
):
    """Both shipped workflows declare full depends_on chains, and the dependency
    checker rejects run_if/args referencing actions not upstream in depends_on."""
    from tracecat.content_pack.dependencies import analyze_content_pack_workflows
    from tracecat.content_pack.manifest import load_workflow_spec
    from tracecat.dsl.common import ActionStatement, DSLEntrypoint, DSLInput
    from tracecat.workspace_sync.schemas import WorkflowResourceSpec

    manifest = load_manifest()
    by_alias = {wf.alias: load_workflow_spec(wf) for wf in manifest.workflows}

    cs_deps = {
        a.ref: list(a.depends_on)
        for a in by_alias["tc_inventory_crowdstrike"].definition.actions
    }
    assert cs_deps == {
        "list_hosts": [],
        "get_hosts": ["list_hosts"],
        "normalize_devices": ["get_hosts"],
        "write_devices": ["normalize_devices"],
    }
    s1_deps = {
        a.ref: list(a.depends_on)
        for a in by_alias["tc_inventory_sentinelone"].definition.actions
    }
    assert s1_deps == {
        "list_inventory": [],
        "normalize_devices": ["list_inventory"],
        "write_devices": ["normalize_devices"],
    }

    shipped_reports = analyze_content_pack_workflows(manifest)
    for alias, report in shipped_reports.items():
        assert report.errors == [], f"{alias}: {report.errors}"

    # Missing depends_on on a downstream action whose run_if & args read upstream ACTIONS.
    broken_spec = WorkflowResourceSpec(
        id="broken-s1",
        version=1,
        alias="tc_inventory_sentinelone",
        definition=DSLInput(
            title="Broken SentinelOne inventory",
            description="Broken inventory workflow missing depends_on",
            entrypoint=DSLEntrypoint(ref="list_inventory"),
            actions=[
                ActionStatement(
                    ref="list_inventory",
                    action="tools.sentinel_one.list_inventory",
                    args={"limit": 10},
                ),
                ActionStatement(
                    ref="normalize_devices",
                    action="core.transform.apply",
                    run_if="${{ FN.not_empty(ACTIONS.list_inventory.result.data || []) }}",
                    args={"value": "${{ ACTIONS.list_inventory.result.data }}"},
                ),
            ],
        ),
    )
    broken_reports = analyze_content_pack_workflows(
        manifest,
        workflow_specs={**by_alias, "tc_inventory_sentinelone": broken_spec},
    )
    s1_errors = broken_reports["tc_inventory_sentinelone"].errors
    assert any("run_if" in err and "ACTIONS.list_inventory" in err for err in s1_errors)
    assert any("args" in err and "ACTIONS.list_inventory" in err for err in s1_errors)
