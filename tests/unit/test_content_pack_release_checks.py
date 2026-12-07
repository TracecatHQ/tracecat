"""Unit tests for built-in content pack release CI checks.

Uses small, self-contained fixture manifests (never the shipped manifest) to
verify both pass and fail cases for every rule:
- SemVer version bump & regression guards
- Append-only released identities (skill, agent, table, workflow, connection, category)
- Additive-only columns on released tables
- Rejection of ``mcp.*`` tools in pack skills
- Rejection of environment overrides in pack workflows, actions, triggers, schedules
- Rejection of preset direct actions deriving to a Connection (or external secrets/MCP)
- End-to-end CLI entrypoint against temp fixture directories
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.check_content_pack_release import main as cli_main
from tracecat.content_pack.release_checks import (
    ActionMetadata,
    ReleaseCheckCode,
    check_content_pack_release,
    check_identities_append_only,
    check_preset_direct_actions,
    check_skill_tools,
    check_tables_additive_only,
    check_version_bump,
    check_workflow_environment_overrides,
    derive_action_connections,
    extract_template_action_metadata,
)
from tracecat.content_pack.types import (
    AgentSlot,
    Category,
    Connection,
    ConnectionSettings,
    ContentPackAgent,
    ContentPackManifest,
    ContentPackSkill,
    ContentPackTable,
    ContentPackTableColumn,
    ContentPackWorkflow,
    OAuthAuth,
    SecretAuth,
    SettingKey,
)
from tracecat.tables.enums import SqlType
from tracecat.workspace_sync.schemas import AgentPresetResourceSpec


def _fixture_manifest(
    *,
    version: str = "0.1.0",
    categories: list[Category] | None = None,
    connections: list[Connection] | None = None,
    skills: list[ContentPackSkill] | None = None,
    agents: list[ContentPackAgent] | None = None,
    workflows: list[ContentPackWorkflow] | None = None,
    tables: list[ContentPackTable] | None = None,
) -> ContentPackManifest:
    return ContentPackManifest(
        version=version,
        categories=categories
        if categories is not None
        else [
            Category(id="edr", name="EDR"),
            Category(id="ticketing", name="Ticketing"),
        ],
        connections=connections
        if connections is not None
        else [
            Connection(
                id="acme_edr",
                name="Acme EDR",
                category="edr",
                namespace="tools.acme_edr",
                auth=[
                    SecretAuth(
                        id="api_key",
                        name="API key",
                        kind="secret",
                        secret="acme_edr",
                        keys=["ACME_EDR_TOKEN"],
                    )
                ],
                settings=ConnectionSettings(
                    variable="acme_edr",
                    keys=[SettingKey(key="base_url", name="Base URL", required=True)],
                ),
            ),
            Connection(
                id="acme_tickets",
                name="Acme Tickets",
                category="ticketing",
                namespace="tools.acme_tickets",
                auth=[
                    OAuthAuth(
                        id="oauth",
                        name="Acme OAuth",
                        kind="oauth",
                        provider_id="acme",
                    )
                ],
            ),
        ],
        skills=skills
        if skills is not None
        else [
            ContentPackSkill(
                slug="tc-edr-acme",
                category="edr",
                connection="acme_edr",
            ),
            ContentPackSkill(
                slug="tc-ticketing-acme",
                category="ticketing",
                connection="acme_tickets",
            ),
        ],
        agents=agents
        if agents is not None
        else [
            ContentPackAgent(
                slug="tc-triage-agent",
                name="Triage agent",
                description="Investigates fixture alerts.",
                instructions="Investigate alerts using connected skills.",
                starter_prompt="Check recent alerts.",
                slots=[
                    AgentSlot(category="edr", required=True),
                    AgentSlot(category="ticketing", required=False),
                ],
            )
        ],
        workflows=workflows
        if workflows is not None
        else [
            ContentPackWorkflow(
                alias="tc_inventory_acme",
                title="Sync Acme devices",
                requires=["acme_edr"],
                writes_tables=["tc_devices"],
            )
        ],
        tables=tables
        if tables is not None
        else [
            ContentPackTable(
                name="tc_devices",
                description="Fixture device inventory.",
                columns=[
                    ContentPackTableColumn(name="hostname", type=SqlType.TEXT),
                    ContentPackTableColumn(
                        name="last_seen_at", type=SqlType.TIMESTAMPTZ
                    ),
                ],
            )
        ],
    )


def _skill_md(slug: str, tools: list[str]) -> str:
    tools_yaml = "\n".join(f"    - {tool}" for tool in tools)
    return (
        "---\n"
        f"name: {slug}\n"
        "description: Fixture skill.\n"
        "metadata:\n"
        "  tools:\n"
        f"{tools_yaml}\n"
        "---\n\n"
        "# Fixture skill\n"
    )


def _codes(violations: list[Any]) -> set[ReleaseCheckCode]:
    return {v.code for v in violations}


# === Version bump rules ===


def test_version_bump_passes_when_unchanged_at_same_version() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    current = _fixture_manifest(version="0.1.0")
    assert check_version_bump(current, baseline) == []


def test_version_bump_fails_when_packaged_content_sha_changes_without_bump() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    current = _fixture_manifest(version="0.1.0")
    violations = check_version_bump(
        current,
        baseline,
        current_content_sha="aaaa",
        baseline_content_sha="bbbb",
    )
    assert [v.code for v in violations] == [ReleaseCheckCode.VERSION_NOT_BUMPED]
    assert "content digest" in violations[0].message.lower()

    bumped = _fixture_manifest(version="0.1.1")
    assert (
        check_version_bump(
            bumped,
            baseline,
            current_content_sha="aaaa",
            baseline_content_sha="bbbb",
        )
        == []
    )


def test_version_bump_fails_when_baseline_content_sha_is_missing_and_cli_prints_refresh_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = _fixture_manifest(version="0.1.0")
    current = _fixture_manifest(version="0.1.0")
    violations = check_version_bump(
        current,
        baseline,
        current_content_sha="aaaa",
        baseline_content_sha=None,
    )
    assert [v.code for v in violations] == [ReleaseCheckCode.INVALID_MANIFEST]
    assert violations[0].subject == "baseline"
    assert "# content_sha:" in violations[0].message

    # Stripping the `# content_sha:` header from the real baseline must fail the CLI
    # and tell the operator how to refresh the baseline digest.
    from scripts.check_content_pack_release import main as cli_main
    from tracecat.content_pack.release_checks import RELEASED_MANIFEST_PATH

    stripped_lines = [
        line
        for line in RELEASED_MANIFEST_PATH.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("# content_sha:")
    ]
    stripped_baseline = tmp_path / "released_manifest.yml"
    stripped_baseline.write_text("\n".join(stripped_lines) + "\n", encoding="utf-8")

    exit_code = cli_main(["--baseline", str(stripped_baseline), "--no-udfs"])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "# content_sha:" in captured.err
    assert "compute_content_pack_sha" in captured.err


def test_check_shipped_content_pack_reports_manifest_validation_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """check_shipped_content_pack must report ContentPackManifestError from
    validate_manifest(check_workflows=True) instead of silently swallowing it."""
    from tracecat.content_pack import release_checks as rc_module
    from tracecat.content_pack.manifest import ContentPackManifestError

    def _fail_workflow_check(*_args: Any, **_kwargs: Any) -> None:
        raise ContentPackManifestError(
            "workflow 'tc_inventory_crowdstrike': schedule must ship offline"
        )

    monkeypatch.setattr(rc_module, "validate_manifest", _fail_workflow_check)
    _, _, violations = rc_module.check_shipped_content_pack(include_udfs=False)
    assert any(
        v.code == ReleaseCheckCode.INVALID_MANIFEST
        and "schedule must ship offline" in v.message
        for v in violations
    )


def test_version_bump_passes_when_content_changes_and_version_increases() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    current = _fixture_manifest(
        version="0.2.0",
        agents=[
            baseline.agents[0].model_copy(
                update={"instructions": "Updated instructions."}
            )
        ],
    )
    assert check_version_bump(current, baseline) == []


def test_version_bump_fails_when_content_changes_without_bump() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    current = _fixture_manifest(
        version="0.1.0",
        agents=[
            baseline.agents[0].model_copy(
                update={"instructions": "Changed without bumping version."}
            )
        ],
    )
    violations = check_version_bump(current, baseline)
    assert _codes(violations) == {ReleaseCheckCode.VERSION_NOT_BUMPED}
    assert "agents" in violations[0].message


def test_version_bump_fails_on_version_regression() -> None:
    baseline = _fixture_manifest(version="0.2.0")
    current = _fixture_manifest(version="0.1.9")
    violations = check_version_bump(current, baseline)
    assert _codes(violations) == {ReleaseCheckCode.VERSION_REGRESSION}


# === Append-only released identities ===


def test_identities_append_only_allows_additions() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    current = _fixture_manifest(
        version="0.2.0",
        skills=[
            *baseline.skills,
            ContentPackSkill(
                slug="tc-edr-acme-extra",
                category="edr",
                connection="acme_edr",
            ),
        ],
        workflows=[
            *baseline.workflows,
            ContentPackWorkflow(
                alias="tc_inventory_acme_v2",
                title="Sync Acme devices v2",
                requires=["acme_edr"],
                writes_tables=["tc_devices"],
            ),
        ],
        tables=[
            *baseline.tables,
            ContentPackTable(
                name="tc_alerts",
                description="Additional table.",
                columns=[ContentPackTableColumn(name="alert_id", type=SqlType.TEXT)],
            ),
        ],
    )
    assert check_identities_append_only(current, baseline) == []


@pytest.mark.parametrize(
    ("drop_identity", "expected_subject"),
    [
        (
            lambda m: m.model_copy(
                update={"version": "0.2.0", "skills": m.skills[:-1]}
            ),
            "skill:tc-ticketing-acme",
        ),
        (
            lambda m: m.model_copy(
                update={"version": "0.2.0", "agents": m.agents[:-1]}
            ),
            "agent:tc-triage-agent",
        ),
        (
            lambda m: m.model_copy(
                update={"version": "0.2.0", "tables": m.tables[:-1]}
            ),
            "table:tc_devices",
        ),
        (
            lambda m: m.model_copy(
                update={"version": "0.2.0", "workflows": m.workflows[:-1]}
            ),
            "workflow:tc_inventory_acme",
        ),
        (
            lambda m: m.model_copy(
                update={"version": "0.2.0", "connections": m.connections[:-1]}
            ),
            "connection:acme_tickets",
        ),
        (
            lambda m: m.model_copy(
                update={"version": "0.2.0", "categories": m.categories[:-1]}
            ),
            "category:ticketing",
        ),
    ],
)
def test_identities_append_only_rejects_removal(
    drop_identity: Callable[[ContentPackManifest], ContentPackManifest],
    expected_subject: str,
) -> None:
    baseline = _fixture_manifest(version="0.1.0")
    current = drop_identity(baseline)

    violations = check_identities_append_only(current, baseline)
    assert _codes(violations) == {ReleaseCheckCode.REMOVED_IDENTITY}
    assert violations[0].subject == expected_subject


def test_identities_append_only_rejects_rename() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    renamed_skill = baseline.skills[0].model_copy(
        update={"slug": "tc-edr-acme-renamed"}
    )
    current = baseline.model_copy(
        update={
            "version": "0.2.0",
            "skills": [renamed_skill, baseline.skills[1]],
        }
    )
    violations = check_identities_append_only(current, baseline)
    assert _codes(violations) == {ReleaseCheckCode.REMOVED_IDENTITY}
    assert violations[0].subject == "skill:tc-edr-acme"


# === Additive-only tables ===


def test_tables_additive_only_allows_adding_column_and_new_table() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    expanded_table = baseline.tables[0].model_copy(
        update={
            "columns": [
                *baseline.tables[0].columns,
                ContentPackTableColumn(name="tags", type=SqlType.JSONB),
            ]
        }
    )
    new_table = ContentPackTable(
        name="tc_users",
        description="New user table.",
        columns=[ContentPackTableColumn(name="email", type=SqlType.TEXT)],
    )
    current = baseline.model_copy(
        update={"version": "0.2.0", "tables": [expanded_table, new_table]}
    )
    assert check_tables_additive_only(current, baseline) == []


def test_tables_additive_only_rejects_removed_or_renamed_column() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    narrowed = baseline.tables[0].model_copy(
        update={
            "columns": [
                ContentPackTableColumn(name="hostname", type=SqlType.TEXT),
                ContentPackTableColumn(name="seen_at", type=SqlType.TIMESTAMPTZ),
            ]
        }
    )
    current = baseline.model_copy(update={"version": "0.2.0", "tables": [narrowed]})
    violations = check_tables_additive_only(current, baseline)
    assert _codes(violations) == {ReleaseCheckCode.REMOVED_TABLE_COLUMN}
    assert "last_seen_at" in violations[0].message


def test_tables_additive_only_rejects_changed_column_type() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    mutated = baseline.tables[0].model_copy(
        update={
            "columns": [
                ContentPackTableColumn(name="hostname", type=SqlType.JSONB),
                ContentPackTableColumn(name="last_seen_at", type=SqlType.TIMESTAMPTZ),
            ]
        }
    )
    current = baseline.model_copy(update={"version": "0.2.0", "tables": [mutated]})
    violations = check_tables_additive_only(current, baseline)
    assert _codes(violations) == {ReleaseCheckCode.CHANGED_TABLE_COLUMN}
    assert "hostname" in violations[0].message


def test_tables_additive_only_rejects_duplicate_columns() -> None:
    baseline = _fixture_manifest(version="0.1.0")
    duplicated = baseline.tables[0].model_copy(
        update={
            "columns": [
                *baseline.tables[0].columns,
                ContentPackTableColumn(name="hostname", type=SqlType.TEXT),
            ]
        }
    )
    current = baseline.model_copy(update={"version": "0.2.0", "tables": [duplicated]})
    violations = check_tables_additive_only(current, baseline)
    assert _codes(violations) == {ReleaseCheckCode.DUPLICATE_TABLE_COLUMN}


# === Skill MCP tool checks ===


def test_skill_tools_passes_for_registry_tools(tmp_path: Path) -> None:
    manifest = _fixture_manifest()
    for slug, tools in (
        ("tc-edr-acme", ["tools.acme_edr.list_alerts"]),
        ("tc-ticketing-acme", ["tools.acme_tickets.create_ticket"]),
    ):
        skill_dir = tmp_path / slug
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(_skill_md(slug, tools), encoding="utf-8")

    assert check_skill_tools(manifest, skills_dir=tmp_path) == []


@pytest.mark.parametrize(
    "bad_tool",
    [
        "mcp.acme.list_alerts",
        "mcp.acme",
        "MCP.acme.list_alerts",
    ],
)
def test_skill_tools_rejects_mcp_tools(bad_tool: str) -> None:
    manifest = _fixture_manifest()
    markdowns = {
        "tc-edr-acme": _skill_md("tc-edr-acme", [bad_tool]),
        "tc-ticketing-acme": _skill_md(
            "tc-ticketing-acme", ["tools.acme_tickets.create_ticket"]
        ),
    }
    violations = check_skill_tools(manifest, skill_markdowns=markdowns)
    assert _codes(violations) == {ReleaseCheckCode.SKILL_MCP_TOOL}
    assert violations[0].subject == "skill:tc-edr-acme"
    assert bad_tool in violations[0].message


def test_skill_tools_rejects_missing_file_and_mismatched_name(tmp_path: Path) -> None:
    manifest = _fixture_manifest()
    bad_dir = tmp_path / "tc-edr-acme"
    bad_dir.mkdir()
    (bad_dir / "SKILL.md").write_text(
        _skill_md("tc-wrong-slug", ["tools.acme_edr.list_alerts"]),
        encoding="utf-8",
    )
    violations = check_skill_tools(manifest, skills_dir=tmp_path)
    assert len(violations) == 2
    assert _codes(violations) == {ReleaseCheckCode.SKILL_INVALID}
    assert {v.subject for v in violations} == {
        "skill:tc-edr-acme",
        "skill:tc-ticketing-acme",
    }


# === Workflow environment override checks ===


def test_workflow_env_overrides_passes_when_no_overrides_set(tmp_path: Path) -> None:
    manifest = _fixture_manifest()
    wf_doc = {
        "type": "workflow",
        "alias": "tc_inventory_acme",
        "definition": {
            "title": "Sync Acme devices",
            "description": "Fixture workflow.",
            "entrypoint": "fetch_devices",
            "config": {"timeout": 300},
            "actions": [
                {
                    "ref": "fetch_devices",
                    "action": "tools.acme_edr.list_devices",
                    "args": {"environment": "production_filter_value"},
                },
                {
                    "ref": "run_helper",
                    "action": "core.workflow.execute",
                    "args": {"workflow_alias": "tc_helper"},
                },
            ],
            "triggers": [
                {"type": "schedule", "ref": "hourly", "args": {"cron": "0 * * * *"}}
            ],
        },
    }
    (tmp_path / "tc_inventory_acme.yml").write_text(
        yaml.safe_dump(wf_doc), encoding="utf-8"
    )
    assert check_workflow_environment_overrides(manifest, workflows_dir=tmp_path) == []


@pytest.mark.parametrize(
    ("wf_doc", "expected_location"),
    [
        (
            {
                "title": "Top config env",
                "config": {"environment": "staging"},
                "actions": [{"ref": "step1", "action": "tools.acme_edr.list_devices"}],
            },
            "config.environment",
        ),
        (
            {
                "definition": {
                    "title": "Definition config env",
                    "config": {"environment": "default"},
                    "actions": [
                        {"ref": "step1", "action": "tools.acme_edr.list_devices"}
                    ],
                }
            },
            "definition.config.environment",
        ),
        (
            {
                "definition": {
                    "title": "Action env override",
                    "actions": [
                        {
                            "ref": "fetch_devices",
                            "action": "tools.acme_edr.list_devices",
                            "environment": "prod",
                        }
                    ],
                }
            },
            "definition.actions.fetch_devices.environment",
        ),
        (
            {
                "definition": {
                    "title": "Subflow args env override",
                    "actions": [
                        {
                            "ref": "call_child",
                            "action": "core.workflow.execute",
                            "args": {
                                "workflow_alias": "tc_child",
                                "environment": "${{ ENV.environment }}",
                            },
                        }
                    ],
                }
            },
            "definition.actions.call_child.args.environment",
        ),
        (
            {
                "schedules": [{"name": "hourly", "environment": "staging"}],
                "definition": {
                    "actions": [
                        {"ref": "step1", "action": "tools.acme_edr.list_devices"}
                    ]
                },
            },
            "schedules.hourly.environment",
        ),
        (
            {
                "definition": {
                    "triggers": [
                        {
                            "type": "schedule",
                            "ref": "hourly",
                            "args": {"environment": "prod"},
                        }
                    ],
                    "actions": [
                        {"ref": "step1", "action": "tools.acme_edr.list_devices"}
                    ],
                }
            },
            "definition.triggers.hourly.args.environment",
        ),
    ],
)
def test_workflow_env_overrides_rejects_every_override_location(
    wf_doc: dict[str, Any],
    expected_location: str,
) -> None:
    manifest = _fixture_manifest()
    violations = check_workflow_environment_overrides(
        manifest,
        workflow_definitions={"tc_inventory_acme": wf_doc},
    )
    assert _codes(violations) == {ReleaseCheckCode.WORKFLOW_ENV_OVERRIDE}
    assert expected_location in violations[0].message


def test_workflow_env_overrides_scans_nested_workflow_yml_files(
    tmp_path: Path,
) -> None:
    manifest = _fixture_manifest()
    nested = tmp_path / "tc_inventory_acme"
    nested.mkdir()
    (nested / "workflow.yml").write_text(
        yaml.safe_dump(
            {
                "environment": "staging",
                "actions": [{"ref": "step1", "action": "tools.acme_edr.list_devices"}],
            }
        ),
        encoding="utf-8",
    )
    violations = check_workflow_environment_overrides(manifest, workflows_dir=tmp_path)
    assert _codes(violations) == {ReleaseCheckCode.WORKFLOW_ENV_OVERRIDE}
    assert violations[0].subject == "workflow:tc_inventory_acme"


# === Preset direct action connection derivation checks ===


def test_preset_direct_actions_allows_zero_connection_core_actions() -> None:
    manifest = _fixture_manifest()
    action_index = {
        "core.cases.create_case": ActionMetadata(
            action_id="core.cases.create_case",
            namespace="core.cases",
        ),
        "core.table.query_rows": ActionMetadata(
            action_id="core.table.query_rows",
            namespace="core.table",
        ),
    }
    preset = AgentPresetResourceSpec(
        id="content_pack:tc-triage-agent",
        slug="tc-triage-agent",
        name="Triage agent",
        actions=["core.cases.create_case", "core.table.query_rows"],
    )
    assert (
        check_preset_direct_actions(
            manifest, action_index=action_index, preset_specs=[preset]
        )
        == []
    )


def test_preset_direct_actions_rejects_connection_by_namespace() -> None:
    manifest = _fixture_manifest()
    preset = AgentPresetResourceSpec(
        id="content_pack:tc-triage-agent",
        slug="tc-triage-agent",
        name="Triage agent",
        actions=["tools.acme_edr.list_alerts"],
    )
    violations = check_preset_direct_actions(
        manifest, action_index={}, preset_specs=[preset]
    )
    assert _codes(violations) == {ReleaseCheckCode.PRESET_DIRECT_ACTION_CONNECTION}
    assert "acme_edr" in violations[0].message


def test_preset_direct_actions_rejects_connection_by_secret_and_oauth() -> None:
    manifest = _fixture_manifest()
    action_index = {
        "tools.acme_sdk.call": ActionMetadata(
            action_id="tools.acme_sdk.call",
            namespace="tools.acme_sdk",
            secret_names=frozenset({"acme_edr"}),
        ),
        "tools.atlassian_like.get_issue": ActionMetadata(
            action_id="tools.atlassian_like.get_issue",
            namespace="tools.atlassian_like",
            oauth_provider_ids=frozenset({"acme"}),
        ),
    }
    preset = AgentPresetResourceSpec(
        id="content_pack:tc-triage-agent",
        slug="tc-triage-agent",
        name="Triage agent",
        actions=["tools.acme_sdk.call", "tools.atlassian_like.get_issue"],
    )
    violations = check_preset_direct_actions(
        manifest, action_index=action_index, preset_specs=[preset]
    )
    assert len(violations) == 2
    assert _codes(violations) == {ReleaseCheckCode.PRESET_DIRECT_ACTION_CONNECTION}
    assert any("acme_edr" in v.message for v in violations)
    assert any("acme_tickets" in v.message for v in violations)


def test_preset_direct_actions_rejects_template_step_secret_and_transitive_step() -> (
    None
):
    manifest = _fixture_manifest()
    template_meta = extract_template_action_metadata(
        {
            "type": "action",
            "definition": {
                "namespace": "tools.custom_helper",
                "name": "fetch",
                "steps": [
                    {
                        "ref": "http",
                        "action": "core.http_request",
                        "args": {
                            "url": "${{ VARS.acme_edr.base_url }}/alerts",
                            "headers": {
                                "Authorization": "Bearer ${{ SECRETS.acme_edr.ACME_EDR_TOKEN }}"
                            },
                        },
                    }
                ],
            },
        }
    )
    assert template_meta is not None

    oauth_template_meta = extract_template_action_metadata(
        {
            "type": "action",
            "definition": {
                "namespace": "tools.oauth_helper",
                "name": "fetch",
                "steps": [
                    {
                        "ref": "http",
                        "action": "core.http_request",
                        "args": {
                            "headers": {
                                "Authorization": "Bearer ${{ SECRETS.acme_oauth.ACME_USER_TOKEN }}"
                            }
                        },
                    }
                ],
            },
        }
    )
    assert oauth_template_meta is not None

    action_index = {
        template_meta.action_id: template_meta,
        oauth_template_meta.action_id: oauth_template_meta,
        "tools.wrapper.call_nested": ActionMetadata(
            action_id="tools.wrapper.call_nested",
            namespace="tools.wrapper",
            step_actions=("tools.custom_helper.fetch",),
        ),
        # Also verify cyclic step graphs terminate cleanly.
        "tools.cycle.a": ActionMetadata(
            action_id="tools.cycle.a",
            namespace="tools.cycle",
            step_actions=("tools.cycle.b",),
        ),
        "tools.cycle.b": ActionMetadata(
            action_id="tools.cycle.b",
            namespace="tools.cycle",
            step_actions=("tools.cycle.a", "tools.acme_edr.list_alerts"),
        ),
    }

    assert derive_action_connections(
        "tools.oauth_helper.fetch", manifest, action_index
    ).connections == frozenset({"acme_tickets"})

    assert derive_action_connections(
        "tools.wrapper.call_nested", manifest, action_index
    ).connections == frozenset({"acme_edr"})
    assert derive_action_connections(
        "tools.cycle.a", manifest, action_index
    ).connections == frozenset({"acme_edr"})

    preset = AgentPresetResourceSpec(
        id="content_pack:tc-triage-agent",
        slug="tc-triage-agent",
        name="Triage agent",
        actions=["tools.wrapper.call_nested"],
    )
    violations = check_preset_direct_actions(
        manifest, action_index=action_index, preset_specs=[preset]
    )
    assert _codes(violations) == {ReleaseCheckCode.PRESET_DIRECT_ACTION_CONNECTION}


def test_preset_direct_actions_rejects_mcp_unowned_secret_and_disallowed_fields() -> (
    None
):
    manifest = _fixture_manifest()
    action_index = {
        "tools.unlisted.lookup": ActionMetadata(
            action_id="tools.unlisted.lookup",
            namespace="tools.unlisted",
            secret_names=frozenset({"unlisted_vendor"}),
        )
    }
    preset = AgentPresetResourceSpec(
        id="content_pack:tc-triage-agent",
        slug="tc-triage-agent",
        name="Triage agent",
        namespaces=["tools.acme_edr"],
        mcp_integrations=["mcp-int-1"],
        actions=["mcp.acme.list_alerts", "tools.unlisted.lookup"],
    )
    violations = check_preset_direct_actions(
        manifest, action_index=action_index, preset_specs=[preset]
    )
    assert _codes(violations) == {
        ReleaseCheckCode.PRESET_DISALLOWED_FIELD,
        ReleaseCheckCode.PRESET_DIRECT_ACTION_MCP,
        ReleaseCheckCode.PRESET_DIRECT_ACTION_UNOWNED_SECRET,
    }


# === Combined orchestrator & CLI ===


def test_check_content_pack_release_passes_for_clean_additive_upgrade(
    tmp_path: Path,
) -> None:
    baseline = _fixture_manifest(version="0.1.0")
    expanded_table = baseline.tables[0].model_copy(
        update={
            "columns": [
                *baseline.tables[0].columns,
                ContentPackTableColumn(name="os", type=SqlType.TEXT),
            ]
        }
    )
    current = baseline.model_copy(
        update={"version": "0.2.0", "tables": [expanded_table]}
    )
    skill_markdowns = {
        "tc-edr-acme": _skill_md("tc-edr-acme", ["tools.acme_edr.list_alerts"]),
        "tc-ticketing-acme": _skill_md(
            "tc-ticketing-acme", ["tools.acme_tickets.create_ticket"]
        ),
    }
    preset = AgentPresetResourceSpec(
        id="content_pack:tc-triage-agent",
        slug="tc-triage-agent",
        name="Triage agent",
        actions=["core.table.query_rows"],
    )
    wf_dir = tmp_path / "workflows"
    wf_dir.mkdir()
    (wf_dir / "tc_inventory_acme.yml").write_text(
        yaml.safe_dump(
            {
                "definition": {
                    "title": "Sync Acme devices",
                    "actions": [
                        {"ref": "fetch", "action": "tools.acme_edr.list_devices"}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    violations = check_content_pack_release(
        current,
        baseline,
        skill_markdowns=skill_markdowns,
        workflows_dir=wf_dir,
        preset_specs=[preset],
        action_index={
            "core.table.query_rows": ActionMetadata(
                action_id="core.table.query_rows", namespace="core.table"
            )
        },
    )
    assert violations == []


def test_cli_entrypoint_passes_and_fails_on_fixture_dirs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = _fixture_manifest(version="0.1.0")
    baseline_path = tmp_path / "released_manifest.yml"
    manifest_path = tmp_path / "manifest.yml"
    skills_dir = tmp_path / "skills"
    workflows_dir = tmp_path / "workflows"
    templates_dir = tmp_path / "templates"
    skills_dir.mkdir()
    workflows_dir.mkdir()
    templates_dir.mkdir()

    baseline_yaml = yaml.safe_dump(baseline.model_dump(mode="json"))
    baseline_path.write_text(baseline_yaml, encoding="utf-8")
    manifest_path.write_text(baseline_yaml, encoding="utf-8")

    for slug, tool in (
        ("tc-edr-acme", "tools.acme_edr.list_alerts"),
        ("tc-ticketing-acme", "tools.acme_tickets.create_ticket"),
    ):
        d = skills_dir / slug
        d.mkdir()
        (d / "SKILL.md").write_text(_skill_md(slug, [tool]), encoding="utf-8")

    rc = cli_main(
        [
            "--manifest",
            str(manifest_path),
            "--baseline",
            str(baseline_path),
            "--skills-dir",
            str(skills_dir),
            "--workflows-dir",
            str(workflows_dir),
            "--templates-dir",
            str(templates_dir),
            "--no-udfs",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert "passed" in captured.out

    # Break two rules: MCP tool in skill + workflow env override.
    (skills_dir / "tc-edr-acme" / "SKILL.md").write_text(
        _skill_md("tc-edr-acme", ["mcp.acme.list_alerts"]), encoding="utf-8"
    )
    (workflows_dir / "tc_inventory_acme.yml").write_text(
        yaml.safe_dump(
            {
                "definition": {
                    "config": {"environment": "prod"},
                    "actions": [
                        {"ref": "fetch", "action": "tools.acme_edr.list_devices"}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    rc_fail = cli_main(
        [
            "--manifest",
            str(manifest_path),
            "--baseline",
            str(baseline_path),
            "--skills-dir",
            str(skills_dir),
            "--workflows-dir",
            str(workflows_dir),
            "--templates-dir",
            str(templates_dir),
            "--no-udfs",
        ]
    )
    captured_fail = capsys.readouterr()
    assert rc_fail == 1
    assert "skill_mcp_tool" in captured_fail.err
    assert "workflow_env_override" in captured_fail.err
