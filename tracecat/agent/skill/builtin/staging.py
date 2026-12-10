"""Materialize selected platform skills as an isolated, skill-only plugin."""

import shutil
import tempfile
import threading
from collections.abc import Sequence
from pathlib import Path

import meteorjson as orjson
import yaml

from tracecat.agent.skill.builtin import PLATFORM_SKILL_PLUGIN_NAME, PLATFORM_SKILLS
from tracecat.agent.skill.frontmatter import (
    normalize_skill_markdown,
    parse_skill_markdown,
    split_skill_markdown_frontmatter,
)

_staged_plugins: dict[tuple[str, ...], Path] = {}
_staged_plugins_lock = threading.Lock()


def cached_platform_skill_plugin(
    *,
    asset_names: Sequence[str],
    vendored_root: Path,
    cache_root: Path,
) -> Path | None:
    """Return this process's staged plugin for the selected platform skills.

    Vendored skills are immutable for the life of the image, so each skill set
    is staged once per process into a fresh directory under ``cache_root`` and
    reused by later turns. Callers mount it read-only; it must never be written
    after staging. Returns None when no catalog skill is selected.
    """
    catalog = {skill.asset_name for skill in PLATFORM_SKILLS}
    key = tuple(sorted({name for name in asset_names if name in catalog}))
    if not key:
        return None
    with _staged_plugins_lock:
        plugin_root = _staged_plugins.get(key)
        if (
            plugin_root is not None
            and (plugin_root / ".claude-plugin" / "plugin.json").is_file()
        ):
            return plugin_root
        cache_root.mkdir(parents=True, exist_ok=True)
        plugin_root = Path(tempfile.mkdtemp(prefix="platform-skills-", dir=cache_root))
        try:
            stage_platform_skill_plugin(
                asset_names=key, vendored_root=vendored_root, plugin_root=plugin_root
            )
        except BaseException:
            shutil.rmtree(plugin_root, ignore_errors=True)
            raise
        _staged_plugins[key] = plugin_root
        return plugin_root


def stage_platform_skill_plugin(
    *,
    asset_names: Sequence[str],
    vendored_root: Path,
    plugin_root: Path,
) -> None:
    """Copy allowlisted image skills without importing plugin hooks or tools."""
    catalog = {skill.asset_name: skill for skill in PLATFORM_SKILLS}
    skills = [catalog[name] for name in dict.fromkeys(asset_names) if name in catalog]
    if not skills:
        return
    if not vendored_root.is_dir():
        raise FileNotFoundError(
            f"Vendored copilot skills directory is required: {vendored_root}"
        )
    for skill in skills:
        source = vendored_root / skill.asset_name
        markdown = normalize_skill_markdown(
            (source / "SKILL.md").read_text(encoding="utf-8")
        )
        frontmatter = parse_skill_markdown(markdown)
        parts = split_skill_markdown_frontmatter(markdown)
        if frontmatter is None or parts is None or frontmatter.name != skill.asset_name:
            raise ValueError(f"Invalid platform skill manifest: {skill.asset_name}")
        destination = plugin_root / "skills" / skill.skill_name
        shutil.copytree(source, destination)
        # The portable name matches its new directory. Authority comes from the
        # catalog/plugin, never a reserved prefix in SKILL.md.
        frontmatter.name = skill.skill_name
        metadata = yaml.safe_dump(
            frontmatter.model_dump(exclude_unset=True), sort_keys=False
        )
        (destination / "SKILL.md").write_text(
            f"---\n{metadata}---\n{parts[1]}", encoding="utf-8"
        )
        # Vendored guidance links to other platform skills by their asset names.
        # Qualify those invocations so a workspace namesake cannot shadow them.
        for document in destination.rglob("*"):
            if document.suffix not in {".md", ".mdx"} or not document.is_file():
                continue
            content = document.read_text(encoding="utf-8")
            for reference in PLATFORM_SKILLS:
                content = content.replace(
                    f"${reference.asset_name}", f"${reference.qualified_name}"
                ).replace(f"`{reference.asset_name}`", f"`{reference.qualified_name}`")
            document.write_text(content, encoding="utf-8")
    manifest_dir = plugin_root / ".claude-plugin"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "plugin.json").write_bytes(
        orjson.dumps({"name": PLATFORM_SKILL_PLUGIN_NAME})
    )
