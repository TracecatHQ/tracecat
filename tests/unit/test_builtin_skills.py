"""Tests for always-on built-in Workspace Chat skills.

Covers explicit skill origin and runtime namespaces, the ``builtin_skills`` config field
threading across the Temporal payload boundary, and the executor staging that
copies vendored skill directories into the per-run skills directory.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from tracecat import config
from tracecat.agent.executor.activity import SandboxedAgentExecutor
from tracecat.agent.skill.builtin import PLATFORM_SKILLS
from tracecat.agent.skill.frontmatter import parse_skill_markdown
from tracecat.agent.skill.schemas import SkillCreate
from tracecat.agent.skill.types import SkillOrigin
from tracecat.executor.enums import ExecutorBackendType

VENDORED_SKILLS_ROOT = Path(config.TRACECAT__COPILOT_SKILLS_DIR)
VENDORED_SKILLS_SKIP_REASON = (
    f"No vendored workspace-chat skills at {config.TRACECAT__COPILOT_SKILLS_DIR}. "
    "The `plugin-skills` Dockerfile stage copies them in at image build time, so "
    "a source checkout does not carry them. Set TRACECAT__COPILOT_SKILLS_DIR to "
    "a populated directory to run these checks locally."
)


def require_vendored_skills() -> Path:
    """Return the vendored tree or skip checks that require its content."""
    from tracecat.agent.skill.builtin import BUILTIN_WORKSPACE_CHAT_SKILLS

    if any(
        not (VENDORED_SKILLS_ROOT / name).is_dir()
        for name in BUILTIN_WORKSPACE_CHAT_SKILLS
    ):
        pytest.skip(VENDORED_SKILLS_SKIP_REASON)
    return VENDORED_SKILLS_ROOT


class TestSkillOrigin:
    def test_workspace_names_do_not_reserve_platform_prefix(self):
        assert SkillCreate(name="tracecat-triage").name == "tracecat-triage"

    def test_platform_origin_is_explicit(self):
        assert all(skill.origin is SkillOrigin.PLATFORM for skill in PLATFORM_SKILLS)
        workspace_chat = next(
            skill for skill in PLATFORM_SKILLS if skill.skill_name == "workspace-chat"
        )
        assert workspace_chat.qualified_name == "tracecat:workspace-chat"


class TestBuiltinSkillsConstant:
    """The built-in skill catalog is well-formed and present on disk."""

    def test_each_builtin_skill_has_skill_md(self):
        from tracecat.agent.skill.builtin import BUILTIN_WORKSPACE_CHAT_SKILLS

        root = require_vendored_skills()
        for name in BUILTIN_WORKSPACE_CHAT_SKILLS:
            assert (root / name / "SKILL.md").is_file()


REPO_SKILLS_ROOT = Path(__file__).parents[2] / "content" / "copilot-skills"
REPO_SKILLS = (
    "tracecat-automation-best-practices",
    "tracecat-slackbot-best-practices",
)


class TestRepoSkillContent:
    """Content checks against the built-in skills kept in this repository."""

    def test_repo_skills_are_in_platform_catalog(self):
        assert {path.name for path in REPO_SKILLS_ROOT.iterdir()} == set(REPO_SKILLS)
        assert set(REPO_SKILLS) < {skill.asset_name for skill in PLATFORM_SKILLS}

    @pytest.mark.parametrize("name", REPO_SKILLS)
    def test_frontmatter_and_links(self, name: str):
        skill_root = REPO_SKILLS_ROOT / name
        parsed = parse_skill_markdown(
            (skill_root / "SKILL.md").read_text(encoding="utf-8")
        )
        assert parsed is not None
        assert parsed.name == name
        for markdown in skill_root.rglob("*.md"):
            content = markdown.read_text(encoding="utf-8")
            assert "TODO:" not in content
            for target in re.findall(r"\]\(([^)#?:]+\.md)\)", content):
                assert (markdown.parent / target).is_file(), (
                    f"Broken reference link {target!r} in {markdown}"
                )


class TestVendoredSkillContent:
    """Content checks against the assembled image skill directory."""

    def test_frontmatter_name_matches_directory(self):
        from tracecat.agent.skill.builtin import BUILTIN_WORKSPACE_CHAT_SKILLS

        root = require_vendored_skills()
        for name in BUILTIN_WORKSPACE_CHAT_SKILLS:
            skill_md = root / name / "SKILL.md"
            match = re.match(
                r"\A---\r?\n(?P<frontmatter>.*?)\r?\n---(?:\r?\n|\Z)",
                skill_md.read_text(encoding="utf-8"),
                re.DOTALL,
            )
            assert match is not None, f"Missing YAML frontmatter in {skill_md}"
            frontmatter = yaml.safe_load(match.group("frontmatter"))
            assert isinstance(frontmatter, dict)
            assert frontmatter.get("name") == name

    def test_relative_reference_links_resolve(self):
        from tracecat.agent.skill.builtin import BUILTIN_WORKSPACE_CHAT_SKILLS

        root = require_vendored_skills()
        for name in BUILTIN_WORKSPACE_CHAT_SKILLS:
            skill_root = root / name
            for markdown in skill_root.rglob("*.md"):
                content = markdown.read_text(encoding="utf-8")
                for target in re.findall(r"\]\((references/[^)#?]+\.md)\)", content):
                    assert (markdown.parent / target).is_file(), (
                        f"Broken reference link {target!r} in {markdown}"
                    )

    def test_no_todo_placeholders(self):
        from tracecat.agent.skill.builtin import BUILTIN_WORKSPACE_CHAT_SKILLS

        root = require_vendored_skills()
        for name in BUILTIN_WORKSPACE_CHAT_SKILLS:
            for markdown in (root / name).rglob("*.md"):
                assert "TODO:" not in markdown.read_text(encoding="utf-8"), (
                    f"TODO placeholder found in {markdown}"
                )

    def test_workspace_chat_adapter_contains_local_docs(self):
        root = require_vendored_skills()
        docs_root = root / "tracecat-workspace-chat" / "references" / "docs"

        assert (docs_root / "docs.json").is_file()
        assert (docs_root / "agents" / "workspace-chat.mdx").is_file()
        assert (docs_root / "automations" / "workflows.mdx").is_file()
        assert (docs_root / "snippets" / "mcp-tools.mdx").is_file()
        assert (docs_root / "automations" / "core-actions" / "_manifest.yaml").is_file()
        assert not any(
            path.suffix.lower() in {".gif", ".jpeg", ".jpg", ".png", ".svg", ".webp"}
            for path in docs_root.rglob("*")
            if path.is_file()
        )


class TestBuiltinSkillsPayloadThreading:
    """``builtin_skills`` survives the AgentConfig <-> payload round-trip."""

    def test_round_trip_preserves_builtin_skills(self):
        from tracecat.agent.types import AgentConfig
        from tracecat.agent.workflow_config import (
            agent_config_from_payload,
            agent_config_to_payload,
        )

        config = AgentConfig(
            model_name="claude",
            model_provider="anthropic",
            builtin_skills=["tracecat-automation-best-practices"],
        )
        restored = agent_config_from_payload(agent_config_to_payload(config))
        assert restored.builtin_skills == ["tracecat-automation-best-practices"]

    def test_round_trip_defaults_to_none(self):
        from tracecat.agent.types import AgentConfig
        from tracecat.agent.workflow_config import (
            agent_config_from_payload,
            agent_config_to_payload,
        )

        config = AgentConfig(model_name="claude", model_provider="anthropic")
        restored = agent_config_from_payload(agent_config_to_payload(config))
        assert restored.builtin_skills is None


def _executor_with_builtin_skills(names: list[str] | None) -> Any:
    """Build a minimal stand-in exposing only what _stage_builtin_skills needs."""
    fake = SimpleNamespace(
        input=SimpleNamespace(
            config=SimpleNamespace(builtin_skills=names),
            subagents=[],
        )
    )
    # Bind the unbound coroutine method to the fake instance.
    fake.stage = SandboxedAgentExecutor._stage_builtin_skills.__get__(fake)
    return fake


class TestResolveBuiltinWorkspaceChatSkills:
    """The config-build gate returns built-in skills only when entitled."""

    @pytest.mark.anyio
    async def test_returns_skills_when_entitled(self, monkeypatch):
        from tracecat.agent.session import service as session_service
        from tracecat.agent.session.service import AgentSessionService

        async def _entitled(session, role):  # noqa: ANN001
            return True

        # Patch the name bound in `service` (imported by value), not in `policy`.
        monkeypatch.setattr(session_service, "is_workspace_chat_entitled", _entitled)

        from tracecat.agent.skill.builtin import BUILTIN_WORKSPACE_CHAT_SKILLS

        svc = SimpleNamespace(session=object(), role=object())
        resolve = AgentSessionService._resolve_builtin_workspace_chat_skills.__get__(
            svc
        )
        result = await resolve()  # ty: ignore[invalid-argument-type]
        assert result == list(BUILTIN_WORKSPACE_CHAT_SKILLS)
        assert result[0] == "tracecat-workspace-chat"
        assert "tracecat-automation-best-practices" in result

    @pytest.mark.anyio
    async def test_returns_none_when_not_entitled(self, monkeypatch):
        from tracecat.agent.session import service as session_service
        from tracecat.agent.session.service import AgentSessionService

        async def _not_entitled(session, role):  # noqa: ANN001
            return False

        monkeypatch.setattr(
            session_service, "is_workspace_chat_entitled", _not_entitled
        )

        svc = SimpleNamespace(session=object(), role=object())
        resolve = AgentSessionService._resolve_builtin_workspace_chat_skills.__get__(
            svc
        )
        assert await resolve() is None  # ty: ignore[invalid-argument-type]


class TestStageBuiltinSkills:
    """The executor resolves the worker's shared, read-only platform plugin."""

    @pytest.fixture(autouse=True)
    def isolated_plugin_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Path:
        from tracecat.agent.executor import activity as activity_mod
        from tracecat.agent.skill.builtin import staging

        cache_root = tmp_path / "skill-cache"
        monkeypatch.setattr(
            activity_mod, "TRACECAT__AGENT_SKILL_CACHE_DIR", str(cache_root)
        )
        monkeypatch.setattr(staging, "_staged_plugins", {})
        monkeypatch.setattr(
            activity_mod, "TRACECAT__EXECUTOR_BACKEND", ExecutorBackendType.NSJAIL
        )
        return cache_root

    @pytest.mark.anyio
    async def test_noop_when_no_builtin_skills(self, tmp_path: Path):
        assert await _executor_with_builtin_skills(None).stage(tmp_path) is None

    @pytest.mark.anyio
    async def test_stages_from_vendored_directory(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        isolated_plugin_cache: Path,
    ):
        """The vendored directory is the source of truth when it exists."""
        from tracecat.agent.executor import activity as activity_mod

        vendored_root = tmp_path / "vendored"
        vendored_skill = vendored_root / "tracecat-automation-best-practices"
        vendored_skill.mkdir(parents=True)
        (vendored_skill / "SKILL.md").write_text(
            "---\nname: tracecat-automation-best-practices\n---\nvendored content"
        )
        monkeypatch.setattr(
            activity_mod.app_config,
            "TRACECAT__COPILOT_SKILLS_DIR",
            str(vendored_root),
        )

        plugin = await _executor_with_builtin_skills(
            ["tracecat-automation-best-practices"]
        ).stage(tmp_path / "job")

        assert plugin is not None
        assert plugin.parent == isolated_plugin_cache
        staged_markdown = (
            plugin / "skills" / "automation-best-practices" / "SKILL.md"
        ).read_text()
        assert staged_markdown.endswith("vendored content")
        frontmatter = parse_skill_markdown(staged_markdown)
        assert frontmatter is not None
        assert frontmatter.name == "automation-best-practices"

    @pytest.mark.anyio
    async def test_direct_backend_stages_a_per_run_copy(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        isolated_plugin_cache: Path,
    ):
        """Without a jail, a run never gets the worker's shared copy."""
        from tracecat.agent.executor import activity as activity_mod

        vendored_skill = tmp_path / "vendored" / "tracecat-automation-best-practices"
        vendored_skill.mkdir(parents=True)
        (vendored_skill / "SKILL.md").write_text(
            "---\nname: tracecat-automation-best-practices\n---\nvendored content"
        )
        monkeypatch.setattr(
            activity_mod.app_config,
            "TRACECAT__COPILOT_SKILLS_DIR",
            str(tmp_path / "vendored"),
        )
        monkeypatch.setattr(
            activity_mod, "TRACECAT__EXECUTOR_BACKEND", ExecutorBackendType.DIRECT
        )
        executor = _executor_with_builtin_skills(["tracecat-automation-best-practices"])

        first = await executor.stage(tmp_path / "job-1")
        second = await executor.stage(tmp_path / "job-2")

        assert first == tmp_path / "job-1" / "platform-skills"
        assert second == tmp_path / "job-2" / "platform-skills"
        assert (
            (first / "skills" / "automation-best-practices" / "SKILL.md")
            .read_text()
            .endswith("vendored content")
        )
        assert not isolated_plugin_cache.exists()

    @pytest.mark.anyio
    async def test_errors_when_vendored_dir_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """An entitled session must not silently run without built-in guidance."""
        from tracecat.agent.executor import activity as activity_mod

        monkeypatch.setattr(
            activity_mod.app_config,
            "TRACECAT__COPILOT_SKILLS_DIR",
            str(tmp_path / "does-not-exist"),
        )

        with pytest.raises(FileNotFoundError, match="Vendored copilot skills"):
            await _executor_with_builtin_skills(
                ["tracecat-automation-best-practices"]
            ).stage(tmp_path / "job")

    @pytest.mark.anyio
    async def test_skips_unknown_or_unprefixed_names(self, tmp_path: Path):
        assert (
            await _executor_with_builtin_skills(
                ["not-prefixed", "tracecat-does-not-exist"]
            ).stage(tmp_path / "job")
            is None
        )


class TestWorkspaceChatPrompt:
    """Workspace Chat enters through the host adapter before generic guidance."""

    def test_requires_adapter_for_all_platform_work(self):
        from tracecat.workspaces.prompts import WorkspaceCopilotPrompts

        instructions = WorkspaceCopilotPrompts().instructions
        platform_section = instructions.split("<platform-guidance>", maxsplit=1)[1]
        platform_section = platform_section.split("</platform-guidance>", maxsplit=1)[0]
        normalized_section = " ".join(platform_section.split())

        assert "tracecat:workspace-chat" in normalized_section
        assert "any Tracecat platform tool" in normalized_section

    def test_workflow_skill_order_is_adapter_then_generic(self):
        from tracecat.workspaces.prompts import WorkspaceCopilotPrompts

        instructions = WorkspaceCopilotPrompts().instructions
        workflow_section = instructions.split("<workflows>", maxsplit=1)[1]
        workflow_section = workflow_section.split("</workflows>", maxsplit=1)[0]

        assert workflow_section.index("tracecat:workspace-chat") < (
            workflow_section.index("tracecat:automation-best-practices")
        )


class TestWorkflowActionDescriptions:
    """Every Workspace Chat workflow tool points to both guidance layers."""

    def test_all_core_workflow_actions_reference_both_skills(self):
        from collections.abc import Mapping

        from tracecat_registry.core import workflow

        action_descriptions: dict[str, str] = {}
        for candidate in vars(workflow).values():
            key = getattr(candidate, "__tracecat_udf_key", None)
            if not isinstance(key, str) or not key.startswith("core.workflow."):
                continue
            metadata = cast(
                Mapping[str, object],
                getattr(candidate, "__tracecat_udf_kwargs", {}),
            )
            description = metadata.get("description")
            assert isinstance(description, str)
            action_descriptions[key] = description

        assert action_descriptions
        for key, description in action_descriptions.items():
            assert "`tracecat:workspace-chat`" in description, key
            assert "`tracecat:automation-best-practices`" in description, key
