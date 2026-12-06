"""Load and validate the content pack that ships in the image."""

from __future__ import annotations

import functools
from pathlib import Path

import yaml

from tracecat.agent.skill.library.catalog import load_library
from tracecat.agent.skill.library.types import LibrarySkill
from tracecat.content_pack.types import (
    BUILTIN_NAME_PREFIX,
    BUILTIN_SLUG_PREFIX,
    ContentPackManifest,
    ContentPackSkill,
)

MANIFEST_PATH = Path(__file__).parent / "manifest.yml"


class ContentPackManifestError(ValueError):
    """The shipped content pack manifest is inconsistent."""


def library_skill(skill: ContentPackSkill) -> LibrarySkill:
    """Resolve a builtin skill from the bundled skill library.

    Raises:
        ContentPackManifestError: When the skill slug is missing from the library.
    """
    entry = load_library().get(skill.slug)
    if entry is None:
        raise ContentPackManifestError(
            f"skill {skill.slug!r}: not found in bundled skill library"
        )
    return entry


def skill_description(skill: ContentPackSkill) -> str:
    """Return a builtin skill's description from the bundled skill library."""
    return library_skill(skill).description or ""


def skill_tools(skill: ContentPackSkill) -> list[str]:
    """Return the tool IDs a builtin skill declares in its SKILL.md frontmatter."""
    return list(library_skill(skill).declared_tools)


def validate_manifest(
    manifest: ContentPackManifest, *, check_library: bool = True
) -> None:
    """Check the graph's references, names and bundled library skills.

    Raises:
        ContentPackManifestError: When the manifest is inconsistent.
    """
    problems: list[str] = []
    categories = {category.id for category in manifest.categories}
    connections = {connection.id: connection for connection in manifest.connections}
    tables = {table.name for table in manifest.tables}
    library = load_library() if check_library else None

    for connection in manifest.connections:
        if connection.category not in categories:
            problems.append(
                f"connection {connection.id!r}: unknown category {connection.category!r}"
            )

    for skill in manifest.skills:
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
        if library is None:
            continue
        entry = library.get(skill.slug)
        if entry is None:
            problems.append(f"skill {skill.slug!r}: not found in bundled skill library")
            continue
        connection = connections.get(skill.connection)
        if connection is not None:
            for tool in entry.declared_tools:
                if tool.rsplit(".", 1)[0] != connection.namespace:
                    problems.append(
                        f"skill {skill.slug!r}: tool {tool!r} is outside "
                        f"{connection.namespace!r}"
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
        raise ContentPackManifestError("; ".join(problems))


@functools.cache
def load_manifest() -> ContentPackManifest:
    """Load the shipped manifest once per process.

    Raises:
        ContentPackManifestError: When the manifest is inconsistent.
    """
    raw = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    manifest = ContentPackManifest.model_validate(raw)
    validate_manifest(manifest, check_library=False)
    return manifest
