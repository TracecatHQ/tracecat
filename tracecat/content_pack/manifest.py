"""Load and validate the content pack that ships in the image."""

from __future__ import annotations

import functools
from pathlib import Path

import yaml
from pydantic import ValidationError

from tracecat import config
from tracecat.agent.skill.frontmatter import SkillFrontmatter, parse_skill_markdown
from tracecat.content_pack.types import (
    BUILTIN_NAME_PREFIX,
    BUILTIN_SLUG_PREFIX,
    Connection,
    ContentPackHypothesisCard,
    ContentPackManifest,
    ContentPackResponseAction,
    ContentPackSkill,
    ContentPackWorkflow,
    content_pack_source_id,
    parse_pack_version,
)
from tracecat.exceptions import TracecatValidationError
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.triage.enums import EvidenceLevel
from tracecat.triage.mitre import validate_mitre
from tracecat.triage.schemas import HypothesisCardCreate
from tracecat.workspace_sync.schemas import (
    ResponseActionCallSpec,
    ResponseActionResourceSpec,
    WorkflowResourceSpec,
)

MANIFEST_FILENAME = "manifest.yml"
SKILL_FILENAME = "SKILL.md"


class ContentPackManifestError(ValueError):
    """The shipped content pack manifest is inconsistent."""


def pack_dir() -> Path:
    """Return the content pack directory from ``TRACECAT__CONTENT_PACK_DIR``.

    Raises:
        ContentPackManifestError: When the directory does not exist, so a
            missing pack fails loudly instead of loading as empty.
    """
    path = Path(config.TRACECAT__CONTENT_PACK_DIR)
    if not path.is_dir():
        raise ContentPackManifestError(
            f"content pack directory {path} does not exist; "
            "set TRACECAT__CONTENT_PACK_DIR to the pack's content directory"
        )
    return path


def skill_markdown_path(skill: ContentPackSkill) -> Path:
    """Return the SKILL.md path for a builtin skill."""
    return pack_dir() / "skills" / skill.slug / SKILL_FILENAME


def read_skill_markdown(skill: ContentPackSkill) -> str:
    """Read a builtin skill's SKILL.md."""
    path = skill_markdown_path(skill)
    if not path.is_file():
        raise ContentPackManifestError(
            f"skill {skill.slug!r}: missing {SKILL_FILENAME}"
        )
    return path.read_text(encoding="utf-8")


def skill_frontmatter(skill: ContentPackSkill) -> SkillFrontmatter:
    """Parse a builtin skill's SKILL.md frontmatter.

    Raises:
        ContentPackManifestError: When the file is missing or has no frontmatter.
    """
    frontmatter = parse_skill_markdown(read_skill_markdown(skill))
    if frontmatter is None:
        raise ContentPackManifestError(
            f"skill {skill.slug!r}: {SKILL_FILENAME} has no frontmatter"
        )
    return frontmatter


def skill_description(skill: ContentPackSkill) -> str:
    """Return a builtin skill's description from its SKILL.md frontmatter."""
    return skill_frontmatter(skill).description or ""


def skill_tools(skill: ContentPackSkill) -> list[str]:
    """Return the tool IDs a builtin skill declares in its SKILL.md frontmatter."""
    return [str(tool) for tool in skill_frontmatter(skill).metadata.tools]


def workflow_yaml_path(workflow: ContentPackWorkflow) -> Path:
    """Return the YAML path for a builtin workflow."""
    return pack_dir() / "workflows" / f"{workflow.alias}.yml"


def read_workflow_yaml(workflow: ContentPackWorkflow) -> str:
    """Read a builtin workflow's YAML file."""
    path = workflow_yaml_path(workflow)
    if not path.is_file():
        raise ContentPackManifestError(
            f"workflow {workflow.alias!r}: missing {path.name}"
        )
    return path.read_text(encoding="utf-8")


def load_workflow_spec(workflow: ContentPackWorkflow) -> WorkflowResourceSpec:
    """Parse a builtin workflow's YAML into a ``WorkflowResourceSpec``."""
    raw = yaml.safe_load(read_workflow_yaml(workflow))
    if not isinstance(raw, dict):
        raise ContentPackManifestError(
            f"workflow {workflow.alias!r}: YAML root must be a mapping"
        )
    payload = {
        **raw,
        "id": raw.get("id") or content_pack_source_id(workflow.alias),
    }
    return WorkflowResourceSpec.model_validate(payload)


def hypothesis_card_yaml_path(card: ContentPackHypothesisCard) -> Path:
    """Return the YAML path for a builtin hypothesis card."""
    return pack_dir() / "hypothesis_cards" / f"{card.slug}.yml"


def read_hypothesis_card_yaml(card: ContentPackHypothesisCard) -> str:
    """Read a builtin hypothesis card's YAML file."""
    path = hypothesis_card_yaml_path(card)
    if not path.is_file():
        raise ContentPackManifestError(
            f"hypothesis card {card.slug!r}: missing {path.name}"
        )
    return path.read_text(encoding="utf-8")


def load_hypothesis_card_spec(card: ContentPackHypothesisCard) -> HypothesisCardCreate:
    """Parse a builtin hypothesis card's YAML."""
    raw = yaml.safe_load(read_hypothesis_card_yaml(card))
    if not isinstance(raw, dict):
        raise ContentPackManifestError(
            f"hypothesis card {card.slug!r}: YAML root must be a mapping"
        )
    return HypothesisCardCreate.model_validate(raw)


def shipped_hypothesis_card_level(slug: str) -> EvidenceLevel | None:
    """The level the pack ships for a built-in card, or None if it has no such card."""
    try:
        manifest = load_manifest()
    except ContentPackManifestError:
        return None
    for card in manifest.hypothesis_cards:
        if card.slug == slug:
            return load_hypothesis_card_spec(card).level
    return None


def response_action_yaml_path(response_action: ContentPackResponseAction) -> Path:
    """Return the YAML path for a builtin response action."""
    return pack_dir() / "response_actions" / f"{response_action.ref}.yml"


def read_response_action_yaml(response_action: ContentPackResponseAction) -> str:
    """Read a builtin response action's YAML file."""
    path = response_action_yaml_path(response_action)
    if not path.is_file():
        raise ContentPackManifestError(
            f"response action {response_action.ref!r}: missing {path.name}"
        )
    return path.read_text(encoding="utf-8")


def load_response_action_spec(
    response_action: ContentPackResponseAction,
) -> ResponseActionResourceSpec:
    """Parse a builtin response-action YAML into a workspace-sync spec."""
    raw = yaml.safe_load(read_response_action_yaml(response_action))
    if not isinstance(raw, dict):
        raise ContentPackManifestError(
            f"response action {response_action.ref!r}: YAML root must be a mapping"
        )
    return ResponseActionResourceSpec.model_validate(
        {**raw, "id": content_pack_source_id(response_action.ref)}
    )


def validate_manifest(
    manifest: ContentPackManifest,
    *,
    check_skills: bool = True,
    check_workflows: bool = True,
) -> None:
    """Check the graph's references, names and packaged skill files.

    Raises:
        ContentPackManifestError: When the manifest is inconsistent.
    """
    problems: list[str] = []
    try:
        parse_pack_version(manifest.version)
    except ValueError as exc:
        problems.append(str(exc))
    categories: set[str] = set()
    for category in manifest.categories:
        if category.id in categories:
            problems.append(f"category {category.id!r}: duplicate id")
        categories.add(category.id)

    connections: dict[str, Connection] = {}
    for connection in manifest.connections:
        if connection.id in connections:
            problems.append(f"connection {connection.id!r}: duplicate id")
        connections[connection.id] = connection

    tables: set[str] = set()
    for table in manifest.tables:
        if table.name in tables:
            problems.append(f"table {table.name!r}: duplicate name")
        tables.add(table.name)

    for connection in manifest.connections:
        if connection.category not in categories:
            problems.append(
                f"connection {connection.id!r}: unknown category {connection.category!r}"
            )

    seen_skills: set[str] = set()
    skill_categories: set[str] = set()
    for skill in manifest.skills:
        if skill.slug in seen_skills:
            problems.append(f"skill {skill.slug!r}: duplicate slug")
        seen_skills.add(skill.slug)
        skill_categories.add(skill.category)
        if not skill.slug.startswith(BUILTIN_SLUG_PREFIX):
            problems.append(f"skill {skill.slug!r}: slug needs {BUILTIN_SLUG_PREFIX!r}")
        if skill.category not in categories:
            problems.append(
                f"skill {skill.slug!r}: unknown category {skill.category!r}"
            )
        if skill.connection not in connections:
            problems.append(
                f"skill {skill.slug!r}: unknown connection {skill.connection!r}"
            )
        if not check_skills:
            continue
        if not skill_markdown_path(skill).is_file():
            problems.append(f"skill {skill.slug!r}: missing {SKILL_FILENAME}")
            continue
        try:
            frontmatter = skill_frontmatter(skill)
        except (ContentPackManifestError, yaml.YAMLError, ValidationError) as exc:
            problems.append(f"skill {skill.slug!r}: invalid {SKILL_FILENAME}: {exc}")
            continue
        if frontmatter.name != skill.slug:
            problems.append(
                f"skill {skill.slug!r}: {SKILL_FILENAME} name is {frontmatter.name!r}"
            )
        connection = connections.get(skill.connection)
        for tool in frontmatter.metadata.tools:
            tool_id = str(tool)
            if tool_id.startswith("mcp."):
                problems.append(
                    f"skill {skill.slug!r}: MCP tool {tool_id!r} is not allowed in v1"
                )
            elif (
                connection is not None
                and tool_id.rsplit(".", 1)[0] != connection.namespace
            ):
                problems.append(
                    f"skill {skill.slug!r}: tool {tool_id!r} is outside "
                    f"{connection.namespace!r}"
                )

    seen_agents: set[str] = set()
    for agent in manifest.agents:
        if agent.slug in seen_agents:
            problems.append(f"agent {agent.slug!r}: duplicate slug")
        seen_agents.add(agent.slug)
        if not agent.slug.startswith(BUILTIN_SLUG_PREFIX):
            problems.append(f"agent {agent.slug!r}: slug needs {BUILTIN_SLUG_PREFIX!r}")
        if not any(slot.required for slot in agent.slots):
            problems.append(f"agent {agent.slug!r}: needs at least one required slot")
        for slot in agent.slots:
            if slot.category not in categories:
                problems.append(
                    f"agent {agent.slug!r}: unknown slot category {slot.category!r}"
                )
            elif slot.required and slot.category not in skill_categories:
                problems.append(
                    f"agent {agent.slug!r}: required slot category "
                    f"{slot.category!r} has no skills"
                )

    seen_workflows: set[str] = set()
    for workflow in manifest.workflows:
        if workflow.alias in seen_workflows:
            problems.append(f"workflow {workflow.alias!r}: duplicate alias")
        seen_workflows.add(workflow.alias)
        if not workflow.alias.startswith(BUILTIN_NAME_PREFIX):
            problems.append(
                f"workflow {workflow.alias!r}: alias needs {BUILTIN_NAME_PREFIX!r}"
            )
        for connection_id in workflow.requires:
            if connection_id not in connections:
                problems.append(
                    f"workflow {workflow.alias!r}: unknown connection {connection_id!r}"
                )
        for connection_id in workflow.extra_requires:
            if connection_id not in connections:
                problems.append(
                    f"workflow {workflow.alias!r}: unknown extra connection {connection_id!r}"
                )
        for connection_id in workflow.optional_branch_overrides:
            if connection_id not in connections:
                problems.append(
                    f"workflow {workflow.alias!r}: unknown optional-branch override "
                    f"{connection_id!r}"
                )
        for waiver in workflow.waived_requires:
            if waiver.connection not in connections:
                problems.append(
                    f"workflow {workflow.alias!r}: unknown waived connection "
                    f"{waiver.connection!r}"
                )
        for table in workflow.writes_tables:
            if table not in tables:
                problems.append(f"workflow {workflow.alias!r}: unknown table {table!r}")
        if not check_workflows:
            continue
        if not workflow_yaml_path(workflow).is_file():
            problems.append(
                f"workflow {workflow.alias!r}: missing {workflow.alias}.yml"
            )
            continue
        try:
            spec = load_workflow_spec(workflow)
        except (ContentPackManifestError, yaml.YAMLError, ValidationError) as exc:
            problems.append(f"workflow {workflow.alias!r}: invalid YAML: {exc}")
            continue
        if spec.alias != workflow.alias:
            problems.append(
                f"workflow {workflow.alias!r}: YAML alias is {spec.alias!r}"
            )
        if spec.definition.title != workflow.title:
            problems.append(
                f"workflow {workflow.alias!r}: YAML title is "
                f"{spec.definition.title!r}, expected {workflow.title!r}"
            )
        if spec.definition.config.environment != DEFAULT_SECRETS_ENVIRONMENT:
            problems.append(
                f"workflow {workflow.alias!r}: environment override "
                f"{spec.definition.config.environment!r} is forbidden in builtin workflows"
            )
        for schedule in spec.schedules or ():
            if schedule.status != "offline":
                problems.append(
                    f"workflow {workflow.alias!r}: packaged schedules must ship offline"
                )

    workflow_aliases = seen_workflows
    seen_response_actions: set[str] = set()
    for response_action in manifest.response_actions:
        ref = str(response_action.ref)
        if ref in seen_response_actions:
            problems.append(f"response action {ref!r}: duplicate ref")
        seen_response_actions.add(ref)
        if not ref.startswith(BUILTIN_NAME_PREFIX):
            problems.append(
                f"response action {ref!r}: ref needs {BUILTIN_NAME_PREFIX!r}"
            )
        if not response_action_yaml_path(response_action).is_file():
            problems.append(f"response action {ref!r}: missing {ref}.yml")
            continue
        try:
            spec = load_response_action_spec(response_action)
        except (ContentPackManifestError, yaml.YAMLError, ValidationError) as exc:
            problems.append(f"response action {ref!r}: invalid YAML: {exc}")
            continue
        if spec.ref != ref:
            problems.append(f"response action {ref!r}: YAML ref is {spec.ref!r}")

        def validate_workflow_target(
            target: ResponseActionCallSpec | ResponseActionResourceSpec | None,
            target_name: str,
            response_action_ref: str = ref,
        ) -> None:
            if target is None:
                return
            if (
                target.workflow_alias is None
                or target.action is not None
                or target.workflow_id is not None
                or target.agent is not None
            ):
                problems.append(
                    f"response action {response_action_ref!r}: "
                    f"{target_name} must target a workflow_alias"
                )
            elif target.workflow_alias not in workflow_aliases:
                problems.append(
                    f"response action {response_action_ref!r}: {target_name} workflow "
                    f"{target.workflow_alias!r} is not in the manifest"
                )

        validate_workflow_target(spec, "target")
        validate_workflow_target(spec.revert, "revert")
        # A check may also call one registry action, such as a read-only lookup.
        if spec.check is not None and spec.check.action is None:
            validate_workflow_target(spec.check, "check")
        elif spec.check is not None and (
            spec.check.workflow_id is not None or spec.check.agent is not None
        ):
            problems.append(
                f"response action {ref!r}: check must target a workflow_alias "
                "or an action"
            )

    seen_cards: set[str] = set()
    for card in manifest.hypothesis_cards:
        if card.slug in seen_cards:
            problems.append(f"hypothesis card {card.slug!r}: duplicate slug")
        seen_cards.add(card.slug)
        if not card.slug.startswith(BUILTIN_NAME_PREFIX):
            problems.append(
                f"hypothesis card {card.slug!r}: slug needs {BUILTIN_NAME_PREFIX!r}"
            )
        if not hypothesis_card_yaml_path(card).is_file():
            problems.append(f"hypothesis card {card.slug!r}: missing {card.slug}.yml")
            continue
        try:
            card_spec = load_hypothesis_card_spec(card)
            validate_mitre(card_spec.mitre_tactic, card_spec.mitre_technique)
        except (
            ContentPackManifestError,
            yaml.YAMLError,
            ValidationError,
            TracecatValidationError,
        ) as exc:
            problems.append(f"hypothesis card {card.slug!r}: invalid YAML: {exc}")
            continue
        if card_spec.slug != card.slug:
            problems.append(
                f"hypothesis card {card.slug!r}: YAML slug is {card_spec.slug!r}"
            )

    for table in manifest.tables:
        if not table.name.startswith(BUILTIN_NAME_PREFIX):
            problems.append(f"table {table.name!r}: name needs {BUILTIN_NAME_PREFIX!r}")
        seen_columns: set[str] = set()
        for column in table.columns:
            if column.name in seen_columns:
                problems.append(
                    f"table {table.name!r}: duplicate column name {column.name!r}"
                )
            seen_columns.add(column.name)

    if problems:
        raise ContentPackManifestError("; ".join(problems))


@functools.cache
def load_manifest() -> ContentPackManifest:
    """Load the shipped manifest once per process.

    Raises:
        ContentPackManifestError: When the manifest is inconsistent.
    """
    manifest_path = pack_dir() / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise ContentPackManifestError(f"missing {manifest_path}")
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest = ContentPackManifest.model_validate(raw)
    validate_manifest(manifest, check_skills=True, check_workflows=True)
    return manifest
