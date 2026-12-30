"""Content pack: manifest checks, status computation and the run-time gate."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.auth.types import Role
from tracecat.content_pack import gate as gate_module
from tracecat.content_pack import router as pack_router
from tracecat.content_pack import service as pack_service_module
from tracecat.content_pack.dependencies import (
    RegistryCatalog,
    analyze_content_pack_workflows,
    validate_content_pack_workflow_dependencies,
)
from tracecat.content_pack.evaluate import (
    evaluate_connection,
    evaluate_content_pack,
)
from tracecat.content_pack.flag import content_pack_enabled
from tracecat.content_pack.gate import (
    BuiltinAgentUnavailableError,
    gate_resolved_skills,
)
from tracecat.content_pack.manifest import (
    ContentPackManifestError,
    load_hypothesis_card_spec,
    load_manifest,
    load_response_action_spec,
    pack_dir,
    shipped_hypothesis_card_level,
    skill_tools,
    validate_manifest,
)
from tracecat.content_pack.schemas import (
    ConnectionTestOutcome,
    ConnectionTestRead,
    ConnectionTestRequest,
    InstallStatusRead,
    ModelStatusRead,
)
from tracecat.content_pack.service import (
    ContentPackDisabledError,
    ContentPackService,
)
from tracecat.content_pack.types import (
    ConnectionFacts,
    ConnectionStatus,
    ContentPackHypothesisCard,
    ContentPackManifest,
    ContentPackResponseAction,
    ContentPackWorkflow,
    ModelUnavailableReason,
    OAuthAuth,
    SecretAuth,
)
from tracecat.dsl.common import DSLEntrypoint, DSLInput
from tracecat.dsl.schemas import ActionStatement, DSLConfig
from tracecat.exceptions import (
    ScopeDeniedError,
    TracecatConflictError,
    TracecatValidationError,
)
from tracecat.feature_flags import FeatureFlag
from tracecat.triage.enums import EvidenceLevel, HypothesisKind, MitreTactic
from tracecat.triage.mitre import validate_mitre
from tracecat.workspace_sync.schemas import WorkflowResourceSpec

pytestmark = pytest.mark.usefixtures("fixture_content_pack_dir")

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


def test_response_action_manifest_validation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manifest = load_manifest()
    response_action_dir = tmp_path / "response_actions"
    response_action_dir.mkdir()
    monkeypatch.setattr(config, "TRACECAT__CONTENT_PACK_DIR", str(tmp_path))
    workflow_alias = manifest.workflows[0].alias

    def _manifest(*refs: str) -> ContentPackManifest:
        return manifest.model_copy(
            update={
                "response_actions": [
                    ContentPackResponseAction(ref=ref) for ref in refs
                ],
                "hypothesis_cards": [],
            }
        )

    def _write(ref: str, *, yaml_ref: str | None = None, **values: Any) -> None:
        payload = {
            "version": 1,
            "type": "response_action",
            "ref": yaml_ref or ref,
            "workflow_alias": workflow_alias,
            **values,
        }
        (response_action_dir / f"{ref}.yml").write_text(
            yaml.safe_dump(payload), encoding="utf-8"
        )

    with pytest.raises(ContentPackManifestError, match="missing tc_missing.yml"):
        validate_manifest(
            _manifest("tc_missing"), check_skills=False, check_workflows=False
        )

    _write("tc_action")
    validate_manifest(_manifest("tc_action"), check_skills=False, check_workflows=False)
    assert (
        load_response_action_spec(ContentPackResponseAction(ref="tc_action")).id
        == "content_pack:tc_action"
    )

    (response_action_dir / "tc_action.yml").write_text("ref: [", encoding="utf-8")
    with pytest.raises(ContentPackManifestError, match="invalid YAML"):
        validate_manifest(
            _manifest("tc_action"), check_skills=False, check_workflows=False
        )

    _write("tc_action", yaml_ref="tc_other")
    with pytest.raises(ContentPackManifestError, match="YAML ref is 'tc_other'"):
        validate_manifest(
            _manifest("tc_action"), check_skills=False, check_workflows=False
        )

    _write("not_tc_action")
    with pytest.raises(ContentPackManifestError, match="ref needs 'tc_'"):
        validate_manifest(
            _manifest("not_tc_action"), check_skills=False, check_workflows=False
        )

    _write("tc_action")
    with pytest.raises(ContentPackManifestError, match="duplicate ref"):
        validate_manifest(
            _manifest("tc_action", "tc_action"),
            check_skills=False,
            check_workflows=False,
        )

    _write("tc_action", workflow_alias="tc_not_in_manifest")
    with pytest.raises(ContentPackManifestError, match="is not in the manifest"):
        validate_manifest(
            _manifest("tc_action"), check_skills=False, check_workflows=False
        )

    _write(
        "tc_action",
        revert={"workflow_alias": "tc_not_in_manifest"},
    )
    with pytest.raises(ContentPackManifestError, match="revert workflow"):
        validate_manifest(
            _manifest("tc_action"), check_skills=False, check_workflows=False
        )

    _write("tc_action", workflow_alias=None, action="core.transform.reshape")
    with pytest.raises(
        ContentPackManifestError, match="target must target a workflow_alias"
    ):
        validate_manifest(
            _manifest("tc_action"), check_skills=False, check_workflows=False
        )

    _write("tc_action", check={"workflow_alias": "tc_not_in_manifest"})
    with pytest.raises(ContentPackManifestError, match="check workflow"):
        validate_manifest(
            _manifest("tc_action"), check_skills=False, check_workflows=False
        )


def test_pack_dir_missing_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(config, "TRACECAT__CONTENT_PACK_DIR", str(tmp_path / "missing"))
    with pytest.raises(ContentPackManifestError, match="TRACECAT__CONTENT_PACK_DIR"):
        pack_dir()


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


def test_validate_manifest_rejects_duplicate_table_columns() -> None:
    manifest = load_manifest()
    table = manifest.tables[0]
    duplicate_table = table.model_copy(
        update={"columns": [*table.columns, table.columns[0]]}
    )
    invalid_manifest = manifest.model_copy(
        update={"tables": [duplicate_table, *manifest.tables[1:]]}
    )

    with pytest.raises(ContentPackManifestError, match="duplicate column name"):
        validate_manifest(
            invalid_manifest,
            check_skills=False,
            check_workflows=False,
        )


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
def content_pack_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )


@pytest.fixture
def facts_with(monkeypatch: pytest.MonkeyPatch, content_pack_on: None):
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
async def test_gate_never_reads_the_pack_when_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, workspace_role: Role
) -> None:
    """Package installs may not ship the pack, so flag-off runs never load it."""
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__CONTENT_PACK_DIR", str(tmp_path / "missing"))
    load_manifest.cache_clear()
    refs = [_ref("tc-edr-crowdstrike"), _ref("mine")]
    try:
        result = await gate_resolved_skills(
            session=cast(Any, None),
            role=workspace_role,
            preset_id=uuid.uuid4(),
            resolved_skills=refs,
        )
    finally:
        load_manifest.cache_clear()
    assert result == refs


@pytest.mark.anyio
async def test_status_refused_when_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, workspace_role: Role
) -> None:
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    monkeypatch.setattr(config, "TRACECAT__CONTENT_PACK_DIR", str(tmp_path / "missing"))
    svc = ContentPackService(cast(Any, None), role=workspace_role)
    with pytest.raises(ContentPackDisabledError):
        await svc.get_status()


# === Snapshot, writer scopes and pack versions ===


def test_build_content_pack_snapshot_and_derived_writer_scopes() -> None:
    from tracecat.content_pack.snapshot import (
        build_content_pack_snapshot,
        content_pack_writer_role,
        content_pack_writer_scopes,
    )
    from tracecat.content_pack.types import CONTENT_PACK_SOURCE_ID_PREFIX
    from tracecat.db.models import Workspace
    from tracecat.workspace_sync.enums import SyncResourceType
    from tracecat.workspace_sync.layout import plan_resource_paths
    from tracecat.workspace_sync.service import _pull_scopes_for_spec

    manifest = load_manifest()
    snapshot, content_sha = build_content_pack_snapshot(manifest)

    assert len(content_sha) == 64
    assert snapshot.commit_sha == content_sha
    assert snapshot.paths == plan_resource_paths(snapshot.spec)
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
        agent_path = snapshot.paths[SyncResourceType.AGENT_PRESET][source_id]
        assert agent_path.startswith("agent_presets/")
        assert agent_path.endswith("/preset.yml")
    for source_id in snapshot.spec.workflows:
        workflow_path = snapshot.paths[SyncResourceType.WORKFLOW][source_id]
        assert workflow_path.startswith("workflows/")
        assert workflow_path.endswith("/definition.yml")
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
    assert "schedule:read" not in scopes
    assert "schedule:create" not in scopes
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


def test_builtin_response_actions_are_snapshotted_with_source_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.content_pack.snapshot import (
        build_content_pack_snapshot,
        content_pack_writer_scopes,
    )
    from tracecat.content_pack.types import CONTENT_PACK_SOURCE_ID_PREFIX
    from tracecat.workspace_sync.enums import SyncResourceType
    from tracecat.workspace_sync.schemas import WorkspaceSpec

    builtin_dir = Path(__file__).resolve().parents[2] / "content" / "builtin"
    monkeypatch.setattr(config, "TRACECAT__CONTENT_PACK_DIR", str(builtin_dir))
    load_manifest.cache_clear()
    manifest = load_manifest()
    snapshot, content_sha = build_content_pack_snapshot(manifest)
    expected_ids = {
        f"{CONTENT_PACK_SOURCE_ID_PREFIX}{action.ref}"
        for action in manifest.response_actions
    }

    assert len(content_sha) == 64
    assert set(snapshot.spec.response_actions) == expected_ids
    assert WorkspaceSpec.model_validate(snapshot.spec.model_dump())
    assert {"case:read", "workflow:update"}.issubset(
        content_pack_writer_scopes(snapshot.spec)
    )
    for source_id, spec in snapshot.spec.response_actions.items():
        assert spec.id == source_id
        assert source_id == f"{CONTENT_PACK_SOURCE_ID_PREFIX}{spec.ref}"
        assert snapshot.paths[SyncResourceType.RESPONSE_ACTION][source_id].startswith(
            "response_actions/"
        )


def test_pack_versions_are_plain_x_y_z() -> None:
    from tracecat.content_pack.types import is_newer_version, parse_pack_version

    assert parse_pack_version("1.10.0") == (1, 10, 0)
    assert is_newer_version("0.10.0", "0.9.9")
    assert not is_newer_version("0.1.0", "0.1.0")
    for bad in ("1.0", "1.0.0-rc.1", "01.0.0", "v1.0.0"):
        with pytest.raises(ValueError, match="X.Y.Z"):
            parse_pack_version(bad)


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
                {
                    "agent:create",
                    "agent:update",
                    "table:create",
                    "table:update",
                    "workflow:create",
                    "workflow:update",
                    "schedule:create",
                    "schedule:update",
                }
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
    assert len(executed_statements) == 5
    # Both Skill and AgentPreset freshness checks must opt out of the soft-delete filter.
    assert executed_statements[0].get_execution_options().get("include_deleted") is True
    assert executed_statements[1].get_execution_options().get("include_deleted") is True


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
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )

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
        validate_content_pack_workflow_dependencies,
    )
    from tracecat.content_pack.types import (
        ContentPackWorkflow,
        RegistryTemplateSummary,
        WaivedConnectionRequirement,
    )
    from tracecat.dsl.common import DSLEntrypoint, DSLInput
    from tracecat.dsl.schemas import ActionStatement, DSLConfig
    from tracecat.workspace_sync.schemas import WorkflowResourceSpec

    manifest = load_manifest()
    catalog = RegistryCatalog(
        templates={
            "tools.crowdstrike.list_hosts": RegistryTemplateSummary(
                step_actions=("tools.falconpy.call_command",),
            ),
            "tools.sentinel_one.list_inventory": RegistryTemplateSummary(
                secrets=frozenset({"sentinel_one"}),
                step_actions=("core.http_request",),
            ),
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

    multi_vendor_extra = ContentPackWorkflow(
        alias="tc_test_wf",
        title="Test",
        requires=["crowdstrike", "okta"],
        extra_requires=["okta"],
    )
    multi_vendor_report = analyze_content_pack_workflows(
        manifest.model_copy(update={"workflows": [multi_vendor_extra]}),
        workflow_specs={"tc_test_wf": spec_cs},
        catalog=catalog,
    )["tc_test_wf"]
    assert multi_vendor_report.errors == []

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

    # 4. Child workflow cycle fails.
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

    # 5. Unknown action (not a template, Python action, or platform action) fails.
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


def test_workflow_dependency_extractor_reads_secrets_from_for_each() -> None:
    manifest = load_manifest()
    workflow = ContentPackWorkflow(
        alias="tc_for_each_secrets",
        title="For each secrets",
        requires=["crowdstrike"],
    )
    action = ActionStatement(
        ref="iterate",
        action="core.transform.reshape",
        args={"value": 1},
        for_each="${{ SECRETS.crowdstrike.CROWDSTRIKE_CLIENT_ID }}",
    )
    spec = WorkflowResourceSpec(
        id="content_pack:tc_for_each_secrets",
        alias=workflow.alias,
        definition=DSLInput(
            title=workflow.title,
            description="",
            entrypoint=DSLEntrypoint(ref=action.ref),
            config=DSLConfig(),
            actions=[action],
        ),
    )

    validate_content_pack_workflow_dependencies(
        manifest.model_copy(update={"workflows": [workflow]}),
        workflow_specs={workflow.alias: spec},
        catalog=RegistryCatalog(
            templates={},
            action_secrets={},
            known_actions=frozenset({"core.transform.reshape"}),
        ),
    )


def test_oauth_secret_owners_and_template_secret_alternatives() -> None:
    from tracecat.content_pack.dependencies import (
        RegistryCatalog,
        analyze_content_pack_workflows,
        parse_registry_template,
    )
    from tracecat.content_pack.types import (
        Connection,
        ContentPackWorkflow,
        TemplateDefinitionSpec,
        WorkflowDependencyErrorCode,
    )
    from tracecat.dsl.common import DSLEntrypoint, DSLInput
    from tracecat.dsl.schemas import ActionStatement
    from tracecat.workspace_sync.schemas import WorkflowResourceSpec

    manifest = load_manifest()
    manifest = manifest.model_copy(
        update={
            "connections": [
                *manifest.connections,
                Connection(
                    id="gmail",
                    name="Gmail",
                    category="email",
                    namespace="tools.gmail",
                    auth=[
                        SecretAuth(
                            id="google_api",
                            name="API credentials",
                            kind="secret",
                            secret="google_api",
                            keys=["GOOGLE_API_CREDENTIALS"],
                        )
                    ],
                ),
                Connection(
                    id="google_cloud_armor",
                    name="Google Cloud Armor",
                    category="waf",
                    namespace="tools.google_cloud_armor",
                    auth=[
                        OAuthAuth(
                            id="google",
                            name="Google",
                            kind="oauth",
                            provider_id="google",
                        )
                    ],
                ),
                Connection(
                    id="google_cloud_logging",
                    name="Google Cloud Logging",
                    category="logs",
                    namespace="tools.google_cloud_logging",
                    auth=[
                        OAuthAuth(
                            id="google_cloud_logging",
                            name="Google Cloud Logging",
                            kind="oauth",
                            provider_id="google_cloud_logging",
                        ),
                        OAuthAuth(
                            id="google",
                            name="Google",
                            kind="oauth",
                            provider_id="google",
                        ),
                    ],
                ),
            ]
        }
    )
    optional = parse_registry_template(
        TemplateDefinitionSpec(
            namespace="tools.example",
            name="optional_credentials",
            secrets=[
                {"name": "google_api", "optional": True},
                {"type": "oauth", "provider_id": "google", "optional": True},
            ],
            steps=[
                {
                    "ref": "request",
                    "action": "core.http_request",
                    "args": {
                        "headers": {
                            "Authorization": "${{ SECRETS.google_api.KEY }}",
                            "OAuth": "${{ SECRETS.google_oauth.GOOGLE_SERVICE_TOKEN }}",
                        }
                    },
                }
            ],
            returns="${{ SECRETS.google_oauth.GOOGLE_SERVICE_TOKEN }}",
        )
    )
    assert optional.secrets == frozenset()
    assert optional.oauth_provider_ids == frozenset({"google"})

    required = parse_registry_template(
        TemplateDefinitionSpec(
            namespace="tools.example",
            name="required_credentials",
            secrets=[{"name": "google_api"}],
            steps=[],
        )
    )
    assert required.secrets == frozenset({"google_api"})
    required_oauth = parse_registry_template(
        TemplateDefinitionSpec(
            namespace="tools.example",
            name="required_oauth_credentials",
            secrets=[{"type": "oauth", "provider_id": "google_cloud_logging"}],
            steps=[
                {
                    "ref": "request",
                    "action": "core.http_request",
                    "args": {
                        "headers": {
                            "Authorization": (
                                "${{ SECRETS.google_cloud_logging_oauth."
                                "GOOGLE_SERVICE_TOKEN }}"
                            )
                        }
                    },
                }
            ],
        )
    )
    assert required_oauth.secrets == frozenset({"google_cloud_logging_oauth"})
    unowned_oauth = parse_registry_template(
        TemplateDefinitionSpec(
            namespace="tools.example",
            name="unowned_oauth_credentials",
            secrets=[{"type": "oauth", "provider_id": "unowned"}],
            steps=[
                {
                    "ref": "request",
                    "action": "core.http_request",
                    "args": {"token": "${{ SECRETS.unowned_oauth.TOKEN }}"},
                }
            ],
        )
    )
    assert unowned_oauth.secrets == frozenset({"unowned_oauth"})
    shared_template = parse_registry_template(
        TemplateDefinitionSpec(
            namespace="tools.example",
            name="shared_google_auth",
            steps=[
                {
                    "ref": "armor",
                    "action": "tools.google_cloud_armor.block_ip",
                    "args": {
                        "token": "${{ SECRETS.google_oauth.GOOGLE_SERVICE_TOKEN }}"
                    },
                }
            ],
        )
    )
    assert shared_template.secrets == frozenset({"google_oauth"})

    def _workflow(
        alias: str,
        requires: list[str],
        actions: list[ActionStatement],
    ) -> tuple[ContentPackWorkflow, WorkflowResourceSpec]:
        workflow = ContentPackWorkflow(
            alias=alias,
            title=alias,
            requires=requires,
        )
        spec = WorkflowResourceSpec(
            id=f"content_pack:{alias}",
            alias=alias,
            definition=DSLInput(
                title=alias,
                description="",
                entrypoint=DSLEntrypoint(ref=actions[0].ref),
                config=DSLConfig(),
                actions=actions,
            ),
        )
        return workflow, spec

    shared_workflow, shared_spec = _workflow(
        "tc_shared_oauth",
        ["google_cloud_armor"],
        [
            ActionStatement(
                ref="api",
                action="tools.google_api.call_api",
                args={"token": "${{ SECRETS.google_oauth.GOOGLE_SERVICE_TOKEN }}"},
            ),
            ActionStatement(
                ref="armor",
                action="tools.google_cloud_armor.block_ip",
                args={},
            ),
        ],
    )
    no_namespace_workflow, no_namespace_spec = _workflow(
        "tc_ambiguous_oauth",
        [],
        [
            ActionStatement(
                ref="api",
                action="tools.google_api.call_api",
                args={"token": "${{ SECRETS.google_oauth.GOOGLE_SERVICE_TOKEN }}"},
            )
        ],
    )
    unknown_workflow, unknown_spec = _workflow(
        "tc_unknown_oauth",
        [],
        [
            ActionStatement(
                ref="api",
                action="tools.google_api.call_api",
                args={"token": "${{ SECRETS.unknown_oauth.TOKEN }}"},
            )
        ],
    )
    optional_workflow, optional_spec = _workflow(
        "tc_optional_template_secret",
        [],
        [
            ActionStatement(
                ref="optional",
                action="tools.example.optional_credentials",
                args={},
            )
        ],
    )
    required_workflow, required_spec = _workflow(
        "tc_required_template_secret",
        ["gmail"],
        [
            ActionStatement(
                ref="required",
                action="tools.example.required_credentials",
                args={},
            )
        ],
    )
    required_oauth_workflow, required_oauth_spec = _workflow(
        "tc_required_oauth_template",
        ["google_cloud_logging"],
        [
            ActionStatement(
                ref="required_oauth",
                action="tools.example.required_oauth_credentials",
                args={},
            )
        ],
    )
    unowned_oauth_workflow, unowned_oauth_spec = _workflow(
        "tc_unowned_oauth_template",
        [],
        [
            ActionStatement(
                ref="unowned_oauth",
                action="tools.example.unowned_oauth_credentials",
                args={},
            )
        ],
    )
    shared_template_workflow, shared_template_spec = _workflow(
        "tc_shared_template_oauth",
        ["google_cloud_armor"],
        [
            ActionStatement(
                ref="shared",
                action="tools.example.shared_google_auth",
                args={},
            )
        ],
    )
    catalog = RegistryCatalog(
        templates={
            "tools.example.optional_credentials": optional,
            "tools.example.required_credentials": required,
            "tools.example.required_oauth_credentials": required_oauth,
            "tools.example.unowned_oauth_credentials": unowned_oauth,
            "tools.example.shared_google_auth": shared_template,
        },
        action_secrets={},
        known_actions=frozenset(
            {
                "core.http_request",
                "tools.google_api.call_api",
                "tools.google_cloud_armor.block_ip",
            }
        ),
    )
    reports = analyze_content_pack_workflows(
        manifest.model_copy(
            update={
                "workflows": [
                    shared_workflow,
                    no_namespace_workflow,
                    unknown_workflow,
                    optional_workflow,
                    required_workflow,
                    required_oauth_workflow,
                    unowned_oauth_workflow,
                    shared_template_workflow,
                ]
            }
        ),
        workflow_specs={
            shared_workflow.alias: shared_spec,
            no_namespace_workflow.alias: no_namespace_spec,
            unknown_workflow.alias: unknown_spec,
            optional_workflow.alias: optional_spec,
            required_workflow.alias: required_spec,
            required_oauth_workflow.alias: required_oauth_spec,
            unowned_oauth_workflow.alias: unowned_oauth_spec,
            shared_template_workflow.alias: shared_template_spec,
        },
        catalog=catalog,
    )
    assert reports[shared_workflow.alias].derived_all == {"google_cloud_armor"}
    assert reports[shared_workflow.alias].errors == []
    assert any(
        diagnostic.code == WorkflowDependencyErrorCode.AMBIGUOUS_SECRET
        for diagnostic in reports[no_namespace_workflow.alias].diagnostics
    )
    assert any(
        diagnostic.code == WorkflowDependencyErrorCode.UNOWNED_SECRET
        for diagnostic in reports[unknown_workflow.alias].diagnostics
    )
    assert reports[optional_workflow.alias].derived_all == set()
    assert reports[optional_workflow.alias].errors == []
    assert reports[required_workflow.alias].derived_all == {"gmail"}
    assert reports[required_workflow.alias].errors == []
    assert reports[required_oauth_workflow.alias].derived_all == {
        "google_cloud_logging"
    }
    assert reports[required_oauth_workflow.alias].errors == []
    assert any(
        diagnostic.code == WorkflowDependencyErrorCode.UNOWNED_SECRET
        for diagnostic in reports[unowned_oauth_workflow.alias].diagnostics
    )
    assert reports[shared_template_workflow.alias].derived_all == {"google_cloud_armor"}
    assert reports[shared_template_workflow.alias].errors == []


def test_workflow_dependency_extractor_rejects_action_environment_override() -> None:
    manifest = load_manifest()
    workflow = ContentPackWorkflow(
        alias="tc_action_environment",
        title="Action environment",
        requires=[],
    )
    action = ActionStatement(
        ref="reshape",
        action="core.transform.reshape",
        args={"value": 1},
        environment="staging",
    )
    spec = WorkflowResourceSpec(
        id="content_pack:tc_action_environment",
        alias=workflow.alias,
        definition=DSLInput(
            title=workflow.title,
            description="",
            entrypoint=DSLEntrypoint(ref=action.ref),
            config=DSLConfig(),
            actions=[action],
        ),
    )

    with pytest.raises(ValueError, match="action 'reshape': environment override"):
        validate_content_pack_workflow_dependencies(
            manifest.model_copy(update={"workflows": [workflow]}),
            workflow_specs={workflow.alias: spec},
            catalog=RegistryCatalog(
                templates={},
                action_secrets={},
                known_actions=frozenset({"core.transform.reshape"}),
            ),
        )


def test_dynamic_child_override_belongs_to_the_child_workflow() -> None:
    manifest = load_manifest()
    parent = ContentPackWorkflow(
        alias="tc_parent",
        title="Parent",
        requires=[],
        dynamic_child_overrides=["dynamic_child"],
    )
    child = ContentPackWorkflow(
        alias="tc_child",
        title="Child",
        requires=[],
    )
    parent_action = ActionStatement(
        ref="call_child",
        action="core.workflow.execute",
        args={"workflow_alias": "tc_child"},
    )
    child_action = ActionStatement(
        ref="dynamic_child",
        action="core.workflow.execute",
        args={"workflow_alias": "${{ ACTIONS.target.result }}"},
        depends_on=["target"],
    )
    child_target = ActionStatement(
        ref="target",
        action="core.transform.apply",
        args={"value": "tc_child"},
    )

    def _spec(
        workflow: ContentPackWorkflow, actions: list[ActionStatement]
    ) -> WorkflowResourceSpec:
        return WorkflowResourceSpec(
            id=f"content_pack:{workflow.alias}",
            alias=workflow.alias,
            definition=DSLInput(
                title=workflow.title,
                description="",
                entrypoint=DSLEntrypoint(ref=actions[0].ref),
                config=DSLConfig(),
                actions=actions,
            ),
        )

    with pytest.raises(
        ValueError,
        match="workflow 'tc_child' action 'dynamic_child': dynamic",
    ):
        validate_content_pack_workflow_dependencies(
            manifest.model_copy(update={"workflows": [parent, child]}),
            workflow_specs={
                parent.alias: _spec(parent, [parent_action]),
                child.alias: _spec(child, [child_target, child_action]),
            },
            catalog=RegistryCatalog(
                templates={},
                action_secrets={},
                known_actions=frozenset(
                    {"core.workflow.execute", "core.transform.apply"}
                ),
            ),
        )


@pytest.mark.anyio
async def test_connection_test_requires_integration_update_for_oauth_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )
    jira = _connection(load_manifest(), "jira")
    oauth_auth = next(auth for auth in jira.auth if isinstance(auth, OAuthAuth))
    secret_auth = next(auth for auth in jira.auth if isinstance(auth, SecretAuth))
    role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        scopes=frozenset({"secret:update", "variable:update"}),
    )
    service = ContentPackService(session=cast(AsyncSession, None), role=role)
    run_probe = AsyncMock(
        return_value=ConnectionTestRead(
            connection_id="jira",
            outcome=ConnectionTestOutcome.OK,
            message="Probe succeeded.",
            tested_at=datetime.now(UTC),
        )
    )
    monkeypatch.setattr(pack_service_module, "run_connection_test", run_probe)

    with pytest.raises(ScopeDeniedError):
        await service.test_connection(
            "jira",
            ConnectionTestRequest(auth_id=oauth_auth.id, persist=False),
        )
    run_probe.assert_not_awaited()

    result = await service.test_connection(
        "jira",
        ConnectionTestRequest(auth_id=secret_auth.id, persist=False),
    )
    assert result.outcome == ConnectionTestOutcome.OK
    run_probe.assert_awaited_once()


@pytest.mark.anyio
async def test_connection_test_saves_fingerprint_computed_before_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )
    role = Role(
        type="service",
        service_id="tracecat-service",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        scopes=frozenset(),
    )
    service = ContentPackService(session=cast(AsyncSession, object()), role=role)
    fingerprint_state = {"value": "before"}
    events: list[str] = []

    async def connection_fingerprints() -> dict[str, str]:
        events.append("fingerprint")
        return {"crowdstrike": fingerprint_state["value"]}

    async def run_probe(*args: Any, **kwargs: Any) -> ConnectionTestRead:
        events.append("probe")
        fingerprint_state["value"] = "after"
        return ConnectionTestRead(
            connection_id="crowdstrike",
            outcome=ConnectionTestOutcome.OK,
            message="Probe succeeded.",
            tested_at=datetime.now(UTC),
        )

    async def save_last_test(
        connection_id: str, result: ConnectionTestRead, fingerprint: str
    ) -> None:
        events.append("save")
        assert connection_id == "crowdstrike"
        assert result.outcome == ConnectionTestOutcome.OK
        assert fingerprint == "before"

    monkeypatch.setattr(service, "_connection_fingerprints", connection_fingerprints)
    monkeypatch.setattr(service, "_save_last_test", save_last_test)
    monkeypatch.setattr(pack_service_module, "run_connection_test", run_probe)

    result = await service.test_connection(
        "crowdstrike",
        ConnectionTestRequest(persist=True),
    )

    assert result.outcome == ConnectionTestOutcome.OK
    assert events == ["fingerprint", "probe", "save"]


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
    from tracecat.content_pack.types import SavedCredentials
    from tracecat.outbound import OutboundRequestDenied

    manifest = load_manifest()
    okta_conn = _connection(manifest, "okta")

    async def _empty_saved(*_args: Any, **_kwargs: Any) -> SavedCredentials:
        return SavedCredentials()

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
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )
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
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )

    dispatched: list[str] = []

    def _recording_client(_origin: str) -> httpx.AsyncClient:
        def _handler(req: httpx.Request) -> httpx.Response:
            dispatched.append(str(req.url))
            return httpx.Response(200)

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    from tracecat.content_pack.types import SavedCredentials

    # 1. Saved secret MUST NOT be sent to a caller-overridden base_url origin.
    async def _saved_okta(*_args: Any, **_kwargs: Any) -> SavedCredentials:
        return SavedCredentials(
            secrets={"OKTA_API_TOKEN": "saved-secret-token"},
            settings={"base_url": "https://saved.okta.com"},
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
    async def _saved_jira_oauth(*_args: Any, **_kwargs: Any) -> SavedCredentials:
        return SavedCredentials(
            settings={"base_url": "https://api.atlassian.com/ex/jira/saved-cloud"},
            oauth_token="saved-oauth-bearer-token",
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
    async def _invalid_saved_okta(*_args: Any, **_kwargs: Any) -> SavedCredentials:
        return SavedCredentials(
            secrets={"OKTA_API_TOKEN": "saved-secret-token"},
            settings={"base_url": "http://saved.okta.com"},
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
    async def _external_secret(*_args: Any, **_kwargs: Any) -> SavedCredentials:
        return SavedCredentials(
            settings={"base_url": "https://saved.okta.com"},
            has_external_secret=True,
        )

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


@pytest.mark.parametrize(
    ("multi_tenant", "flag_on", "expected"),
    [
        (False, True, True),
        (False, False, False),
        (True, True, False),
        (True, False, False),
    ],
)
def test_content_pack_enabled_needs_single_tenant_and_flag(
    monkeypatch: pytest.MonkeyPatch,
    multi_tenant: bool,
    flag_on: bool,
    expected: bool,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", multi_tenant)
    flags = {FeatureFlag.BUILTIN_CONTENT_PACK} if flag_on else set()
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", flags)
    assert content_pack_enabled() is expected


@pytest.mark.anyio
async def test_install_endpoint_refused_when_flag_off(
    monkeypatch: pytest.MonkeyPatch, workspace_role: Role
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    install_role = workspace_role.model_copy(
        update={
            "scopes": frozenset(
                {
                    "agent:create",
                    "agent:update",
                    "table:create",
                    "table:update",
                    "workflow:create",
                    "workflow:update",
                    "schedule:create",
                    "schedule:update",
                }
            )
        }
    )
    with pytest.raises(HTTPException) as exc:
        await pack_router.install_content_pack(
            role=install_role, session=cast(Any, None)
        )
    assert exc.value.status_code == 403
    detail: object = exc.value.detail
    assert isinstance(detail, dict)
    assert detail.get("code") == "content_pack_disabled"


@pytest.mark.anyio
async def test_startup_apply_skipped_when_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tracecat.content_pack import service as pack_service

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())

    def _no_session() -> Any:
        raise AssertionError("startup apply opened a session with the flag off")

    monkeypatch.setattr(
        pack_service, "get_async_session_bypass_rls_context_manager", _no_session
    )
    await pack_service.apply_content_pack_on_startup()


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


def test_google_oauth_connects_both_google_connections_and_unlocks_response_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin_dir = Path(__file__).resolve().parents[2] / "content" / "builtin"
    monkeypatch.setattr(config, "TRACECAT__CONTENT_PACK_DIR", str(builtin_dir))
    load_manifest.cache_clear()
    manifest = load_manifest()
    action = next(
        action
        for action in manifest.response_actions
        if (load_response_action_spec(action).workflow_alias or "").startswith(
            "tc_gcp_cloud_armor_"
        )
    )
    install = InstallStatusRead(
        installed=True,
        response_action_ids={str(action.ref): uuid.uuid4()},
    )
    missing_pack = evaluate_content_pack(
        manifest,
        _facts(),
        model=READY_MODEL,
        install=install,
    )
    missing_action = next(
        status
        for status in missing_pack.response_actions
        if status.ref == str(action.ref)
    )
    assert missing_action.ready is False
    assert missing_action.missing_connections == ["google_cloud_armor"]

    pack = evaluate_content_pack(
        manifest,
        _facts(oauth={"google"}),
        model=READY_MODEL,
        install=install,
    )

    connections = {connection.id: connection for connection in pack.connections}
    assert connections["google_cloud_armor"].status == ConnectionStatus.CONNECTED
    assert connections["google_cloud_logging"].status == ConnectionStatus.CONNECTED
    response_action = next(
        status for status in pack.response_actions if status.ref == str(action.ref)
    )
    assert response_action.installed is True
    assert response_action.ready is True
    assert response_action.requires == ["google_cloud_armor"]
    assert response_action.missing_connections == []
    assert (
        response_action.ref
        in connections["google_cloud_armor"].unlocks_response_actions
    )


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
    assert result.root.detail[0].loc is None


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
                    "result": {
                        "status_code": 200,
                        "body": {"resources": ["qa-aid-0001", "qa-aid-0002"]},
                    }
                },
                "get_hosts": {
                    "result": {
                        "status_code": 200,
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
                        },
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


def test_crowdstrike_inventory_fails_when_falcon_rejects_the_request() -> None:
    """FalconPy returns a 401 as data, so the workflow guards it with core.require."""
    from tracecat_registry.core.require import require

    from tracecat.content_pack.manifest import load_workflow_spec
    from tracecat.expressions.eval import eval_templated_object

    workflow = next(
        wf for wf in load_manifest().workflows if wf.alias == "tc_inventory_crowdstrike"
    )
    actions = {a.ref: a for a in load_workflow_spec(workflow).definition.actions}
    for check_ref, source_ref in (
        ("check_list_hosts", "list_hosts"),
        ("check_get_hosts", "get_hosts"),
    ):
        check = actions[check_ref]
        assert check.action == "core.require"
        ok, rejected = (
            eval_templated_object(
                check.args["conditions"],
                operand={"ACTIONS": {source_ref: {"result": {"status_code": code}}}},
            )
            for code in (200, 401)
        )
        assert require(conditions=ok) is True
        with pytest.raises(ValueError, match="must evaluate to true"):
            require(conditions=rejected)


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
        "check_list_hosts": ["list_hosts"],
        "get_hosts": ["check_list_hosts"],
        "check_get_hosts": ["get_hosts"],
        "normalize_devices": ["check_get_hosts"],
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


def test_dependency_report_exposes_structured_error_codes() -> None:
    from tracecat.content_pack.dependencies import (
        RegistryCatalog,
        analyze_content_pack_workflows,
    )
    from tracecat.content_pack.types import (
        ContentPackWorkflow,
        RegistryTemplateSummary,
        WorkflowDependencyErrorCode,
    )
    from tracecat.dsl.common import ActionStatement, DSLEntrypoint, DSLInput
    from tracecat.dsl.schemas import DSLConfig
    from tracecat.workspace_sync.schemas import WorkflowResourceSpec

    manifest = load_manifest()
    catalog = RegistryCatalog(
        templates={
            "tools.crowdstrike.list_hosts": RegistryTemplateSummary(
                step_actions=("tools.falconpy.call_command",),
            ),
        },
        action_secrets={"tools.falconpy.call_command": frozenset({"crowdstrike"})},
        known_actions=frozenset({"tools.falconpy.call_command"}),
    )
    wf_undeclared = ContentPackWorkflow(alias="tc_codes_wf", title="Codes", requires=[])
    spec = WorkflowResourceSpec(
        id="content_pack:tc_codes_wf",
        alias="tc_codes_wf",
        definition=DSLInput(
            title="Codes",
            description="",
            entrypoint=DSLEntrypoint(ref="a"),
            config=DSLConfig(),
            actions=[
                ActionStatement(ref="a", action="tools.crowdstrike.list_hosts", args={})
            ],
        ),
    )
    report = analyze_content_pack_workflows(
        manifest.model_copy(update={"workflows": [wf_undeclared]}),
        workflow_specs={"tc_codes_wf": spec},
        catalog=catalog,
    )["tc_codes_wf"]
    codes = {d.code for d in report.diagnostics}
    assert WorkflowDependencyErrorCode.UNDECLARED_CONNECTION in codes
    # Drift is suppressed when an undeclared-connection error is already present.
    assert WorkflowDependencyErrorCode.REQUIRES_DRIFT not in codes

    # Unsorted requires triggers REQUIRES_DRIFT without undeclared/not-derived.
    wf_unsorted = ContentPackWorkflow(
        alias="tc_codes_wf",
        title="Codes",
        requires=["okta", "crowdstrike"],
        extra_requires=["okta"],
    )
    drift_report = analyze_content_pack_workflows(
        manifest.model_copy(update={"workflows": [wf_unsorted]}),
        workflow_specs={"tc_codes_wf": spec},
        catalog=catalog,
    )["tc_codes_wf"]
    drift_codes = {d.code for d in drift_report.diagnostics}
    assert WorkflowDependencyErrorCode.REQUIRES_DRIFT in drift_codes


def test_load_registry_catalog_accepts_null_secrets_and_extracts_udf_secrets(
    tmp_path: Path,
) -> None:
    from tracecat.content_pack.dependencies import load_registry_catalog

    template_file = tmp_path / "null_secrets.yml"
    template_file.write_text(
        "definition:\n"
        "  namespace: tools.example\n"
        "  name: ping\n"
        "  secrets: null\n"
        "  steps:\n"
        "    - ref: call\n"
        "      action: core.http_request\n",
        encoding="utf-8",
    )

    catalog = load_registry_catalog(tmp_path)
    assert "tools.example.ping" in catalog.templates
    assert catalog.templates["tools.example.ping"].step_actions == (
        "core.http_request",
    )
    assert catalog.action_secrets.get("tools.falconpy.call_command") == frozenset(
        {"crowdstrike"}
    )
    # Optional secrets on core.http_request (mtls, ca_cert) must not become required.
    assert "core.http_request" not in catalog.action_secrets

    # Non-optional OAuth secrets must not be treated as SecretAuth names.
    from tracecat.content_pack.dependencies import _extract_udf_metadata

    def _fake_udf() -> None:
        return None

    setattr(_fake_udf, "__tracecat_udf", True)
    setattr(_fake_udf, "__tracecat_udf_key", "tools.example.oauth_action")
    setattr(
        _fake_udf,
        "__tracecat_udf_kwargs",
        {
            "secrets": [
                {"type": "oauth", "name": "slack_oauth", "optional": False},
                {"type": "custom", "name": "custom_api", "optional": False},
            ]
        },
    )
    meta = _extract_udf_metadata(_fake_udf)
    assert meta is not None
    assert meta.secret_names == frozenset({"custom_api"})

    # SavedCredentials must never expose decrypted secrets or tokens in repr().
    from tracecat.content_pack.types import SavedCredentials

    rendered = repr(
        SavedCredentials(
            secrets={"API_KEY": "secret-value-123"},
            settings={"base_url": "https://example.com"},
            oauth_token="oauth-token-456",
        )
    )
    assert "secret-value-123" not in rendered
    assert "oauth-token-456" not in rendered


def test_hypothesis_card_manifest_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manifest = load_manifest()
    card_dir = tmp_path / "hypothesis_cards"
    card_dir.mkdir()
    monkeypatch.setattr(config, "TRACECAT__CONTENT_PACK_DIR", str(tmp_path))

    def _check(*slugs: str) -> None:
        validate_manifest(
            manifest.model_copy(
                update={
                    "response_actions": [],
                    "hypothesis_cards": [
                        ContentPackHypothesisCard(slug=slug) for slug in slugs
                    ],
                }
            ),
            check_skills=False,
            check_workflows=False,
        )

    def _write(name: str, /, **values: Any) -> None:
        slug = name
        payload = {"slug": slug, "title": "Card", **values}
        (card_dir / f"{slug}.yml").write_text(yaml.safe_dump(payload), encoding="utf-8")

    with pytest.raises(ContentPackManifestError, match="missing tc_missing.yml"):
        _check("tc_missing")

    _write("tc_card", mitre_tactic="execution", mitre_technique="T1059", level="high")
    _check("tc_card")
    spec = load_hypothesis_card_spec(ContentPackHypothesisCard(slug="tc_card"))
    assert spec.mitre_technique == "T1059"

    with pytest.raises(ContentPackManifestError, match="duplicate slug"):
        _check("tc_card", "tc_card")

    _write("card")
    with pytest.raises(ContentPackManifestError, match="slug needs 'tc_'"):
        _check("card")

    _write("tc_renamed", slug="tc_other")
    with pytest.raises(ContentPackManifestError, match="YAML slug is 'tc_other'"):
        _check("tc_renamed")

    _write("tc_sub", mitre_technique="T1059.001")
    with pytest.raises(ContentPackManifestError, match="invalid YAML"):
        _check("tc_sub")

    _write("tc_wrong_tactic", mitre_tactic="impact", mitre_technique="T1059")
    with pytest.raises(ContentPackManifestError, match="invalid YAML"):
        _check("tc_wrong_tactic")

    _write("tc_bad_level", level="severe")
    with pytest.raises(ContentPackManifestError, match="invalid YAML"):
        _check("tc_bad_level")


def test_shipped_hypothesis_cards_cover_every_tactic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pack = Path(__file__).resolve().parents[2] / "content" / "builtin"
    monkeypatch.setattr(config, "TRACECAT__CONTENT_PACK_DIR", str(pack))
    load_manifest.cache_clear()
    manifest = load_manifest()
    specs = [load_hypothesis_card_spec(card) for card in manifest.hypothesis_cards]

    slugs = {spec.slug for spec in specs}
    files = {path.stem for path in (pack / "hypothesis_cards").glob("*.yml")}
    assert slugs == files
    notice = (pack / "hypothesis_cards" / "NOTICE.md").read_text(encoding="utf-8")
    assert "Detection Rule License (DRL) 1.1" in notice

    malicious = [spec for spec in specs if spec.kind == HypothesisKind.MALICIOUS]
    benign = [spec for spec in specs if spec.kind == HypothesisKind.BENIGN]
    assert 40 <= len(malicious) <= 65
    assert len(benign) >= 5
    assert {spec.mitre_tactic for spec in malicious} == set(MitreTactic)
    # Only a person makes a card decisive.
    assert all(spec.level is not EvidenceLevel.DECISIVE for spec in specs)
    assert shipped_hypothesis_card_level(specs[0].slug) is specs[0].level
    assert shipped_hypothesis_card_level("tc_no_such_card") is None
    techniques = [spec.mitre_technique for spec in malicious]
    assert len(techniques) == len(set(techniques))
    for spec in malicious:
        validate_mitre(spec.mitre_tactic, spec.mitre_technique)
        assert spec.description
        assert spec.log_source
        assert spec.reference is not None
        assert spec.reference.startswith("https://github.com/SigmaHQ/sigma/blob/")
        assert f"`{spec.slug}`" in notice
    for spec in benign:
        assert spec.mitre_technique is None
        assert spec.reference is None
