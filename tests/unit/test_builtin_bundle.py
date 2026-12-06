"""Builtin bundle: manifest checks, status computation and the run-time gate."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tracecat.agent.skill.types import ResolvedSkillRef
from tracecat.auth.types import Role
from tracecat.builtin_bundle import gate as gate_module
from tracecat.builtin_bundle.evaluate import evaluate_bundle, evaluate_connection
from tracecat.builtin_bundle.gate import (
    BuiltinAgentUnavailableError,
    gate_resolved_skills,
)
from tracecat.builtin_bundle.manifest import (
    BundleManifestError,
    load_manifest,
    skill_tools,
    validate_manifest,
)
from tracecat.builtin_bundle.schemas import InstallStatusRead, ModelStatusRead
from tracecat.builtin_bundle.types import (
    BundleManifest,
    ConnectionFacts,
    ConnectionStatus,
    ModelUnavailableReason,
    OAuthAuth,
    SecretAuth,
)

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


def _connection(manifest: BundleManifest, connection_id: str):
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
    assert manifest.connections
    assert manifest.agents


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
    with pytest.raises(BundleManifestError, match="slug needs"):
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


def _bundle(facts: ConnectionFacts, model: ModelStatusRead = READY_MODEL):
    return evaluate_bundle(load_manifest(), facts, model=model, install=NOT_INSTALLED)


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
    assert triage.ready
    assert not _agent(bundle, "tc-detection-agent").ready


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
    calls: list[int] = []

    def _set(facts: ConnectionFacts) -> list[int]:
        async def _connection_facts(self) -> ConnectionFacts:
            calls.append(1)
            return facts

        monkeypatch.setattr(
            gate_module.BuiltinBundleFactsService,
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
    assert [ref.skill_name for ref in result] == ["tc-edr-crowdstrike", "mine"]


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
