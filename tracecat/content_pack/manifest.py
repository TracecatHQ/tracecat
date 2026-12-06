"""Load and validate the content pack that ships in the image."""

from __future__ import annotations

import functools
from pathlib import Path

import yaml
from pydantic import ValidationError

from tracecat.agent.skill.frontmatter import SkillFrontmatter, parse_skill_markdown
from tracecat.content_pack.types import (
    BUILTIN_NAME_PREFIX,
    BUILTIN_SLUG_PREFIX,
    Connection,
    ContentPackManifest,
    ContentPackSkill,
    parse_pack_version,
)

PACK_DIR = Path(__file__).parent
MANIFEST_PATH = PACK_DIR / "manifest.yml"
SKILLS_DIR = PACK_DIR / "skills"
SKILL_FILENAME = "SKILL.md"


class ContentPackManifestError(ValueError):
    """The shipped content pack manifest is inconsistent."""


def skill_markdown_path(skill: ContentPackSkill) -> Path:
    """Return the package-data SKILL.md path for a builtin skill."""
    return SKILLS_DIR / skill.slug / SKILL_FILENAME


def read_skill_markdown(skill: ContentPackSkill) -> str:
    """Read a builtin skill's packaged SKILL.md."""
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


def validate_manifest(
    manifest: ContentPackManifest, *, check_skills: bool = True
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
        for table in workflow.writes_tables:
            if table not in tables:
                problems.append(f"workflow {workflow.alias!r}: unknown table {table!r}")

    for table in manifest.tables:
        if not table.name.startswith(BUILTIN_NAME_PREFIX):
            problems.append(f"table {table.name!r}: name needs {BUILTIN_NAME_PREFIX!r}")

    if problems:
        raise ContentPackManifestError("; ".join(problems))


@functools.cache
def load_manifest() -> ContentPackManifest:
    """Load the shipped manifest once per process.

    Raises:
        ContentPackManifestError: When the manifest is inconsistent.
    """
    raw = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    manifest = ContentPackManifest.model_validate(raw)
    validate_manifest(manifest, check_skills=True)
    return manifest
