"""Load and validate the builtin bundle that ships in the image."""

from __future__ import annotations

import functools
from pathlib import Path

import yaml

from tracecat.agent.skill.frontmatter import SkillFrontmatter, parse_skill_markdown
from tracecat.builtin_bundle.types import (
    BUILTIN_NAME_PREFIX,
    BUILTIN_SLUG_PREFIX,
    BundleManifest,
    BundleSkill,
)

BUNDLE_DIR = Path(__file__).parent / "bundle"
MANIFEST_PATH = BUNDLE_DIR / "manifest.yml"
SKILL_FILENAME = "SKILL.md"


class BundleManifestError(ValueError):
    """The shipped bundle manifest is inconsistent."""


def skill_markdown_path(skill: BundleSkill) -> Path:
    return BUNDLE_DIR / "skills" / skill.path / SKILL_FILENAME


def read_skill_markdown(skill: BundleSkill) -> str:
    return skill_markdown_path(skill).read_text(encoding="utf-8")


def skill_frontmatter(skill: BundleSkill) -> SkillFrontmatter:
    """Parse a builtin skill's SKILL.md frontmatter.

    Raises:
        BundleManifestError: When the file has no frontmatter.
    """
    frontmatter = parse_skill_markdown(read_skill_markdown(skill))
    if frontmatter is None:
        raise BundleManifestError(f"skill {skill.slug!r}: SKILL.md has no frontmatter")
    return frontmatter


def skill_tools(skill: BundleSkill) -> list[str]:
    """Return the tool IDs a builtin skill declares in its SKILL.md frontmatter."""
    return [str(tool) for tool in skill_frontmatter(skill).metadata.tools]


def validate_manifest(manifest: BundleManifest) -> None:
    """Check the graph's references, names and skill files.

    Raises:
        BundleManifestError: When the manifest is inconsistent.
    """
    problems: list[str] = []
    categories = {category.id for category in manifest.categories}
    connections = {connection.id: connection for connection in manifest.connections}
    tables = {table.name for table in manifest.tables}

    for connection in manifest.connections:
        if connection.category not in categories:
            problems.append(
                f"connection {connection.id!r}: unknown category {connection.category!r}"
            )

    for skill in manifest.skills:
        expected_slug = BUILTIN_SLUG_PREFIX + skill.path.replace("/", "-")
        if skill.slug != expected_slug:
            problems.append(f"skill {skill.slug!r}: slug must be {expected_slug!r}")
        if skill.category not in categories:
            problems.append(
                f"skill {skill.slug!r}: unknown category {skill.category!r}"
            )
        if skill.connection not in connections:
            problems.append(
                f"skill {skill.slug!r}: unknown connection {skill.connection!r}"
            )
        if not skill_markdown_path(skill).is_file():
            problems.append(f"skill {skill.slug!r}: missing {SKILL_FILENAME}")
            continue
        frontmatter = skill_frontmatter(skill)
        connection = connections.get(skill.connection)
        if connection is not None:
            for tool in skill_tools(skill):
                if tool.rsplit(".", 1)[0] != connection.namespace:
                    problems.append(
                        f"skill {skill.slug!r}: tool {tool!r} is outside "
                        f"{connection.namespace!r}"
                    )
        if frontmatter.name != skill.slug:
            problems.append(
                f"skill {skill.slug!r}: SKILL.md name is {frontmatter.name!r}"
            )
        for tool in frontmatter.metadata.tools:
            if str(tool).startswith("mcp."):
                problems.append(
                    f"skill {skill.slug!r}: MCP tool {tool!r} is not allowed in v1"
                )

    for agent in manifest.agents:
        if not agent.slug.startswith(BUILTIN_SLUG_PREFIX):
            problems.append(f"agent {agent.slug!r}: slug needs {BUILTIN_SLUG_PREFIX!r}")
        if not any(slot.required for slot in agent.slots):
            problems.append(f"agent {agent.slug!r}: needs at least one required slot")
        for slot in agent.slots:
            if slot.category not in categories:
                problems.append(
                    f"agent {agent.slug!r}: unknown slot category {slot.category!r}"
                )

    for workflow in manifest.workflows:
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
        raise BundleManifestError("; ".join(problems))


@functools.cache
def load_manifest() -> BundleManifest:
    """Load the shipped manifest once per process.

    Raises:
        BundleManifestError: When the manifest is inconsistent.
    """
    raw = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    manifest = BundleManifest.model_validate(raw)
    validate_manifest(manifest)
    return manifest
